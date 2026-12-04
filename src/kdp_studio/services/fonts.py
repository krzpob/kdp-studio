"""Kontrola czcionek napisów przed pierwszym wywołaniem API (FR-14, FR-15, FR-19, FR-21).

Pillow rysuje brakujący znak jako pusty prostokąt bez ostrzeżenia, więc brak znaków rynku
w czcionce napisów jest błędem danych, zanim krok wyda pieniądze na grafiki. Te same teksty
(napis strony FR-14, tytuł, podtytuł i opis okładki) nie mogą zawierać chronionej nazwy.
"""

from __future__ import annotations

from kdp_studio.config import AppConfig
from kdp_studio.pipeline.fonts import FontError, missing_chars
from kdp_studio.pipeline.output import IDEAS_FILE
from kdp_studio.pipeline.protected import ProtectedNames
from kdp_studio.services.errors import DataError
from kdp_studio.services.progress import Progress, warn


def glyph_problems(config: AppConfig, market: str, which: str, extra: str = "") -> list[str]:
    """Znaki tekstów rynku (FR-19) i `extra`, których brakuje w czcionce napisów: `which` to
    `belongs_to` (strona FR-14) albo `cover` (tytuł okładki). Brak pliku sprawdza kto inny."""
    profile = config.markets.markets[market]
    config = config.for_market(market)
    key_suffix = f" albo font rynku {market} w markets.yaml" if profile.font else ""
    if which == "belongs_to":
        path, key = config.settings.belongs_to_page.font_path, "belongs_to_page.font"
        text = profile.required_chars() + config.belongs_to_text(market) + extra
    else:
        path, key = config.settings.cover.title_font_path, "cover.title_font"
        text = profile.required_chars() + extra
    if not path.is_file():
        return []
    try:
        missing = missing_chars(path, text)
    except FontError as e:
        return [str(e)]
    if not missing:
        return []
    return [
        f"czcionka {path.name} ({key} w settings.yaml{key_suffix}) nie ma znaków „{missing}” "
        "potrzebnych "
        f"dla rynku {market} ({profile.name}); w druku byłyby puste prostokąty. Dodaj do "
        "assets/fonts/ czcionkę z tymi znakami (licencja OFL) i wskaż ją w settings.yaml"
    ]


def check_glyphs(config: AppConfig, market: str, which: str, extra: str = "") -> None:
    """Kontrola znaków czcionki przed pierwszym wywołaniem API (FR-19); brak to DataError.

    Te same teksty (napis strony FR-14, tytuł, podtytuł i opis okładki) nie mogą zawierać
    chronionej nazwy (FR-21), np. po ręcznej poprawce `ideas.json`."""
    problems = glyph_problems(config, market, which, extra)
    texts = [extra]
    if which == "belongs_to":
        texts.append(config.belongs_to_text(market))
    names = ProtectedNames.from_config(config)
    problems += [
        f"tekst {'strony „This book belongs to…”' if which == 'belongs_to' else 'okładki'} "
        f"zawiera chronioną nazwę: {', '.join(map(str, hits))}; popraw metadane w {IDEAS_FILE}"
        for text in texts
        if (hits := names.find(text))
    ]
    if problems:
        raise DataError(problems)


def warn_glyphs(config: AppConfig, market: str, progress: Progress) -> None:
    """Nowa książka: ostrzeżenie, gdy czcionki napisów nie mają znaków rynku. Strona FR-14
    i okładka sprawdzą je ponownie i nie wystartują; strony do Canvy powstają normalnie."""
    warn(
        progress,
        [
            f"{problem} (strona „This book belongs to…” i okładka nie powstaną bez tego)"
            for which in ("belongs_to", "cover")
            for problem in glyph_problems(config, market, which)
        ],
    )


def check_font(config: AppConfig) -> None:
    """FR-14: czcionka napisu musi istnieć, zanim program wyda pieniądze na grafiki."""
    settings = config.settings.belongs_to_page
    if not settings.font_path.is_file():
        raise DataError(
            [f"brak czcionki {settings.font_path} (belongs_to_page.font w settings.yaml)"]
        )
