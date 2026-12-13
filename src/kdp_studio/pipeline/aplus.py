"""FR-24: krok A+ Content (`kdp-studio aplus`): plan modułów, grafiki, teksty, podgląd, manifest.

Bez wywołań API powstaje plan (moduły, strony, tabela porównawcza) i wszystkie grafiki. API
wołają tylko teksty (jedno wywołanie LLM, przy zakazanych sformułowaniach jedno ponowienie),
opcjonalnie pokolorowana strona i opcjonalnie grafiki kolumn z modelu (motywy z profilu wieku,
`aplus.features.source: generated`, jedno wywołanie na kolumnę, zapamiętywane po hashu).
Układ `banners` (#131) ma zamiast kolumn i nakładki trzy banery z napisami na obrazie: model
daje jedno tło na książkę i pokolorowaną stronę, a napisy, okładkę i karty rysuje program.
Ponowne uruchomienie robi tylko to, co się zmieniło: grafiki według hasha okładki, stron
i ustawień, teksty według hasha metadanych i faktów; teksty poprawione ręcznie
w `aplus/texts.yaml` zostają.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import yaml
from PIL import Image
from pydantic import ValidationError

from kdp_studio.characters import image_anchors, without_names
from kdp_studio.config import (
    AplusBanned,
    AplusComparisonBook,
    AplusFeatureTheme,
    AplusLayout,
    AppConfig,
    MarketProfile,
)
from kdp_studio.models import BookIdeas, PageIdea
from kdp_studio.pipeline import aplus_banners as banners
from kdp_studio.pipeline import aplus_images as images
from kdp_studio.pipeline.aplus_backdrop import BackdropMaker
from kdp_studio.pipeline.aplus_models import (
    BANNER_MODULES,
    BANNERS,
    EDITOR_MODULES,
    FOUR_COLUMNS,
    AplusBackdrop,
    AplusBackgroundInfo,
    AplusBannersInfo,
    AplusColorPage,
    AplusCopy,
    AplusFeatureImage,
    AplusFileInfo,
    AplusInfo,
    AplusModuleInfo,
    BannerCopy,
    ChartColumn,
    HeaderCopy,
    OverlayCopy,
    alt_key,
)
from kdp_studio.pipeline.aplus_preview import (
    PREVIEW_FILE,
    PreviewField,
    PreviewModule,
    render_preview,
)
from kdp_studio.pipeline.aplus_qa import FeatureQAResult, check_feature, page_format
from kdp_studio.pipeline.aplus_text import (
    AplusWriter,
    alt_issues,
    apply_limits,
    banner_copies,
    caption_issues,
    copy_issues,
    overlay_body,
)
from kdp_studio.pipeline.cost import CostTracker
from kdp_studio.pipeline.fonts import FontError, missing_chars
from kdp_studio.pipeline.listing import book_facts, fact_lines
from kdp_studio.pipeline.manifest import Manifest, ManifestPage, sha256_bytes, sha256_file
from kdp_studio.pipeline.output import write_bytes_atomic
from kdp_studio.pipeline.protected import ProtectedNames
from kdp_studio.providers.base import (
    ImageProvider,
    ImageRequest,
    ProviderError,
    TextProvider,
    VisionProvider,
)

APLUS_DIR = "aplus"
TEXTS_FILE = "texts.yaml"
RAW_DIR = "raw"
REJECTED_DIR = "rejected"
OVERLAY_PAGES = 3
BANNER_PAGES = 3  # strony na banerze ze stronami (układ `banners`)
COLOR_PROMPT = (
    "Color this black-and-white coloring page as a finished, neatly colored page, as if a "
    "child colored it with bright crayons and markers. Keep every line, shape and the "
    "composition exactly as they are; only fill the areas with color. White paper around the "
    "drawing. No text, no letters, no frame."
)
FEATURE_ASPECT = "1:1"
# Grafika kolumny z modelu: scena motywu z profilu wieku, strona książki jako referencja.
# Ograniczenia są w kodzie, nie w profilu: A+ nie może wprowadzać w błąd co do produktu.
FEATURE_PROMPT = (
    "A realistic, softly lit photo for the product page of a printed coloring book: {scene}. "
    "The coloring page in the photo is the reference image: keep its drawing, every line and "
    "shape, unchanged. The page shows {page_scene}. The book's format: {format}.{theme} "
    "Any blank sheet or back of a sheet "
    "stays plain white paper with nothing on it. Only hands may appear: no faces, "
    "no heads, no whole people. The book is a glued paperback with plain white paper: no "
    "spiral binding, no perforated edges, no thick card pages. No text, no letters, no "
    "numbers, no logos, no brand marks, no watermarks. Square composition."
)


class AplusError(Exception):
    """Książka nie jest gotowa do A+ albo plik tekstów ma zły format (kod 1)."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


# --- Plan --------------------------------------------------------------------------------------


def aplus_blockers(book_dir: Path, manifest: Manifest) -> list[str]:
    """Czego brakuje do A+: stron `ok` (FR-17) i okładki `ok` z plikami (FR-15)."""
    problems = []
    missing = [
        p.name
        for p in manifest.pages
        if p.status != "ok" or not (book_dir / f"{p.name}.png").is_file()
    ]
    if missing:
        problems.append(
            f"strony bez statusu ok: {', '.join(missing)}; najpierw kdp-studio images i "
            f"finalize {book_dir}"
        )
    cover = manifest.cover
    files = cover.files if cover is not None else None
    if cover is None or cover.status != "ok" or files is None:
        problems.append(f"brak gotowej okładki (FR-15): najpierw kdp-studio cover {book_dir}")
    else:
        for name in (files.png, files.front):
            if name is None or not (book_dir / name).is_file():
                problems.append(f"brak pliku okładki {name}: kdp-studio cover {book_dir}")
    return problems


def spread(pages: Sequence[ManifestPage], count: int) -> list[ManifestPage]:
    """`count` stron rozłożonych równo po książce."""
    if count <= 0 or not pages:
        return []
    step = len(pages) / count
    indexes = dict.fromkeys(int(step * i + step / 2) for i in range(min(count, len(pages))))
    return [pages[i] for i in indexes]


@dataclass
class AplusPlan:
    modules: list[str]
    skipped: dict[str, str]
    features: list[ManifestPage]
    sheets: list[ManifestPage]
    strip: list[ManifestPage]
    chart: list[ChartColumn]
    warnings: list[str] = field(default_factory=list)
    # Układ `banners`: strona banera „przed i po” w `colored`, strony trzeciego banera w `sheets`.
    layout: AplusLayout = "classic"
    colored: list[ManifestPage] = field(default_factory=list)


def _trim_text(trim: Sequence[float]) -> str:
    width, height = trim
    cm = f"{round(width * 2.54, 1):g} × {round(height * 2.54, 1):g} cm"
    return f"{width:g} × {height:g} in ({cm})"


def chart_column(
    book_dir: Path,
    manifest: Manifest,
    title: str,
    config: AppConfig,
    market: MarketProfile,
    labels: dict[str, str],
    asin: str | None,
) -> ChartColumn:
    """Kolumna tabeli porównawczej z manifestu książki (bez wywołań API)."""
    age = config.ages.get(manifest.input.age)
    age_text = market.terms.age_phrase(age.age_range if age is not None else None)
    return ChartColumn(
        asin=asin,
        book=str(book_dir),
        title=title,
        rows={
            labels["age"]: age_text,
            labels["pages"]: str(manifest.input.pages),
            labels["size"]: _trim_text(manifest.layout.trim_in),
        },
    )


def published_asin(manifest: Manifest) -> str | None:
    """ASIN opublikowanej książki (FR-28); None, gdy nie ma wpisu `published`."""
    return None if manifest.published is None else manifest.published.asin


def comparison_chart(
    book_dir: Path,
    manifest: Manifest,
    title: str,
    books: Sequence[AplusComparisonBook],
    config: AppConfig,
    market: MarketProfile,
    labels: dict[str, str],
    load: Callable[[Path], tuple[Manifest, str]],
) -> tuple[list[ChartColumn], list[str]]:
    """Kolumny tabeli: ta książka (gdy nie ma jej na liście, na początku) i książki
    z konfiguracji. ASIN bez wpisu w konfiguracji bierze się z manifestu opublikowanej książki
    (FR-28); ta książka może zostać bez ASIN, inna bez niego albo bez manifestu wypada
    z ostrzeżeniem. Najwyżej 6 kolumn."""
    warnings: list[str] = []
    columns: list[ChartColumn] = []
    here = book_dir.resolve()
    own_asin = published_asin(manifest)
    if all(Path(b.book).resolve() != here for b in books):
        columns.append(chart_column(book_dir, manifest, title, config, market, labels, own_asin))
    for entry in books:
        path = Path(entry.book)
        if path.resolve() == here:
            asin = entry.asin or own_asin
            columns.append(chart_column(book_dir, manifest, title, config, market, labels, asin))
            continue
        try:
            other, other_title = load(path)
        except (OSError, ValueError, KeyError) as e:
            warnings.append(
                f"tabela porównawcza: pominięto {entry.asin or path.name} ({path}): {e}"
            )
            continue
        asin = entry.asin or published_asin(other)
        if asin is None:
            warnings.append(
                f"tabela porównawcza: pominięto {path.name}: brak ASIN (podaj asin albo oznacz "
                f"książkę: kdp-studio published {path} --asin …)"
            )
            continue
        columns.append(chart_column(path, other, other_title, config, market, labels, asin))
    if len(columns) > 6:
        warnings.append(f"tabela porównawcza: najwyżej 6 książek, pominięto {len(columns) - 6}")
        columns = columns[:6]
    return columns, warnings


def plan_aplus(
    book_dir: Path,
    manifest: Manifest,
    title: str,
    config: AppConfig,
    market: MarketProfile,
    labels: dict[str, str] | None,
    books: Sequence[AplusComparisonBook],
    load: Callable[[Path], tuple[Manifest, str]],
    layout: AplusLayout = "classic",
) -> AplusPlan:
    """Moduły w kolejności, strony do grafik i tabela porównawcza; bez wywołań API."""
    settings = config.settings.aplus
    in_banners = layout == "banners"
    modules: list[str] = list(BANNER_MODULES if in_banners else settings.modules)
    skipped: dict[str, str] = {}
    warnings: list[str] = []
    chart: list[ChartColumn] = []
    if "logo" in modules:
        logo = settings.logo_path
        if logo is None:
            skipped["logo"] = (
                "brak banera: ustaw aplus.logo (plik 600 × 180 przygotowany poza programem)"
            )
        elif not logo.is_file():
            skipped["logo"] = f"brak pliku banera {logo} (aplus.logo)"
    if "comparison" in modules:
        if labels is None:
            chart, reason = [], "brak etykiet tabeli dla języka rynku (aplus_texts w markets.yaml)"
        else:
            chart, chart_warnings = comparison_chart(
                book_dir, manifest, title, books, config, market, labels, load
            )
            warnings += chart_warnings
            reason = "tabela porównawcza potrzebuje co najmniej 2 książek (aplus.comparison)"
        if len(chart) < 2:
            chart = []
            index = modules.index("comparison")
            if in_banners:
                modules.pop(index)
                if books:  # bez podanych książek układ ma po prostu 4 moduły
                    warnings.append(f"{reason}: moduł pominięty")
            elif "header_pages" in modules:
                modules.pop(index)
                warnings.append(f"{reason}: moduł pominięty")
            else:
                modules[index] = "header_pages"
                warnings.append(f"{reason}: w jej miejscu drugi mockup (strony wnętrza)")
    cover = manifest.cover
    used = set()
    if cover is not None:
        used = {cover.front_page, *cover.thumbnails}
    ready = [p for p in manifest.pages if p.status == "ok"]
    rest = [p for p in ready if p.name not in used] or ready
    if in_banners:
        colored = _colored_page(manifest, ready) or (spread(rest, 1) or rest)[0]
        others = [p for p in rest if p is not colored] or [colored]
        picked = (spread(others, BANNER_PAGES) * BANNER_PAGES)[:BANNER_PAGES]
        return AplusPlan(modules, skipped, [], picked, [], chart, warnings, layout, [colored])
    columns = settings.features.columns if "features" in modules else 0
    sheets = settings.header_pages.count if "header_pages" in modules else 0
    strip = OVERLAY_PAGES if "overlay_facts" in modules else 0
    picked = spread(rest, columns + sheets + strip)
    if len(picked) < columns + sheets + strip:
        picked = (picked * (columns + sheets + strip))[: columns + sheets + strip]
    groups: list[list[ManifestPage]] = [[], [], []]
    sizes = [columns, sheets, strip]
    cursor = 0
    for page in picked:  # na zmianę, żeby każda grafika miała strony z całej książki
        while len(groups[cursor % 3]) >= sizes[cursor % 3]:
            cursor += 1
        groups[cursor % 3].append(page)
        cursor += 1
    return AplusPlan(modules, skipped, groups[0], groups[1], groups[2], chart, warnings)


def _colored_page(manifest: Manifest, ready: Sequence[ManifestPage]) -> ManifestPage | None:
    """Strona, która ma już pokolorowaną wersję z modelu: zapłacona, więc baner ją bierze."""
    info = manifest.aplus
    if info is None:
        return None
    by_name = {page.name: page for page in ready}
    entries = [info.banners.color_page if info.banners is not None else None, info.color_page]
    return next((by_name[e.page] for e in entries if e is not None and e.page in by_name), None)


def copied_plan(info: AplusInfo, pages: Sequence[ManifestPage], config: AppConfig) -> AplusPlan:
    """Plan A+ kopii na inny rynek (FR-29): moduły i strony z manifestu oryginału. Tabela
    porównawcza jest pusta, bo pokazuje książki z rynku oryginału."""
    by_name = {page.name: page for page in pages}
    used: dict[str, list[ManifestPage]] = {
        name: []
        for name in ("features", "header_pages", "overlay_facts", "banner_colored", "banner_pages")
    }
    skipped: dict[str, str] = {}
    for module in info.modules:
        if module.name in used:
            used[module.name] = [by_name[name] for name in module.pages if name in by_name]
    logo = config.settings.aplus.logo_path
    if logo is None or not logo.is_file():
        skipped["logo"] = "brak pliku banera (aplus.logo)"
    skipped["comparison"] = (
        "tabela porównawcza do uzupełnienia książkami z rynku kopii (aplus.comparison)"
    )
    modules = [m.name for m in info.modules]
    return AplusPlan(
        modules=modules,
        skipped={name: reason for name, reason in skipped.items() if name in modules},
        features=used["features"],
        sheets=used["header_pages"] or used["banner_pages"],
        strip=used["overlay_facts"],
        chart=[],
        layout=info.layout,
        colored=used["banner_colored"][:1],
    )


# --- Hashe -------------------------------------------------------------------------------------


def _sha(parts: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def images_inputs_sha256(
    book_dir: Path,
    manifest: Manifest,
    plan: AplusPlan,
    config: AppConfig,
    color: Path | None,
    generated: Sequence[Path] = (),
    drawn: Sequence[str] = (),
) -> str:
    """Hash wejść grafik: pliki okładki i stron, ustawienia, baner, pokolorowana strona
    i grafiki z modelu. `drawn`: napisy układu `banners` i ich czcionka."""
    cover = manifest.cover
    assert cover is not None and cover.files is not None
    settings = config.settings.aplus
    unused = {"limits", "comparison", "color_page", "layout", "banners"}
    parts = [
        settings.model_dump_json(exclude=unused),
        json.dumps(plan.modules),
        json.dumps(cover.geometry, sort_keys=True),
    ]
    for name in (cover.files.png, cover.files.front):
        assert name is not None
        parts.append(sha256_file(book_dir / name))
    for page in [*plan.features, *plan.sheets, *plan.strip]:
        parts.append(f"{page.name}:{sha256_file(book_dir / f'{page.name}.png')}")
    logo = settings.logo_path
    if logo is not None and logo.is_file():
        parts.append(sha256_file(logo))
    if color is not None:
        parts.append(sha256_file(color))
    parts += [f"generated:{sha256_file(path)}" for path in generated]
    if plan.layout == "banners":
        look = settings.banners.model_dump_json(exclude={"limits", "background_prompt"})
        pages = [f"{p.name}:{sha256_file(book_dir / f'{p.name}.png')}" for p in plan.colored]
        parts += ["banners", look, *pages, *drawn]
    return _sha(parts)


def texts_inputs_sha256(
    ideas: BookIdeas,
    facts: Sequence[str],
    scenes: Sequence[str],
    market: MarketProfile,
    config: AppConfig,
    banned: AplusBanned | None,
    images: Sequence[tuple[str, str]] = (),
    extra: Sequence[str] = (),
) -> str:
    """Hash wejść tekstów: metadane, fakty, sceny kolumn, opisy grafik (do tekstów
    alternatywnych), rynek, limity i zakazane słowa; `extra`: limity napisów na banerach."""
    book = ideas.book
    return _sha(
        [
            book.title,
            book.subtitle,
            book.description,
            *facts,
            *scenes,
            *(f"{key}: {what}" for key, what in images),
            market.model_dump_json(),
            config.settings.aplus.limits.model_dump_json(),
            "" if banned is None else banned.model_dump_json(),
            *extra,
        ]
    )


# --- Teksty ----------------------------------------------------------------------------------


def dump_texts(copy: AplusCopy) -> bytes:
    data = copy.model_dump(exclude_none=True)
    header = (
        "# Teksty modułów A+ (FR-24). Możesz je poprawić: program ich nie nadpisze przy kolejnym\n"
        "# `kdp-studio aplus`. Usuń plik, żeby powstały od nowa.\n"
    )
    return (header + yaml.safe_dump(data, allow_unicode=True, sort_keys=False)).encode("utf-8")


def load_texts(path: Path) -> AplusCopy:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        return AplusCopy.model_validate(data)
    except (yaml.YAMLError, ValidationError, UnicodeDecodeError) as e:
        raise AplusError([f"{path}: zły format tekstów A+ ({e})"]) from e


def _filled(kept: AplusCopy, fresh: AplusCopy) -> AplusCopy:
    """Poprawione teksty uzupełnione polami, których nie miały (po zmianie układu)."""
    missing = {
        name: getattr(fresh, name)
        for name in AplusCopy.model_fields
        if name != "alt" and getattr(kept, name) is None
    }
    return kept.model_copy(update={**missing, "alt": {**fresh.alt, **kept.alt}})


# --- Zdanie na banerze okładki -------------------------------------------------------------------


def banner_sentence(manifest: Manifest, config: AppConfig, market: MarketProfile) -> str:
    """„52 coloring pages for Kids Ages 6–8”: liczba stron i wiek z manifestu, w języku rynku.
    Rynek bez tekstów opisu (`texts.listing`) dostaje samą nazwę książki z wiekiem."""
    age = config.ages.get(manifest.input.age)
    audience = market.terms.age_phrase(age.age_range if age is not None else None)
    texts = config.markets.texts_for(market.locale)
    if texts is None or not texts.listing:
        return f"{market.terms.coloring_book} {audience}"
    lines = fact_lines(book_facts(manifest, config), texts.listing, single_sided_fact=False)
    return f"{lines[0]} {audience}"


# --- Wykonanie ---------------------------------------------------------------------------------


@dataclass
class AplusOutcome:
    info: AplusInfo
    written_images: bool
    texts_source: str  # "model", "zapisane", "poprawione ręcznie", "brak"
    budget_exceeded: bool = False
    provider_error: ProviderError | None = None


FeatureReason = Literal["new", "redo", "check"]


@dataclass(frozen=True)
class FeatureWork:
    """Kolumna z grafiką z modelu do zrobienia (`new`, `redo`: --redo-feature) albo zapisana
    grafika do kontroli (`check`)."""

    column: int  # od 1
    label: str  # motyw kolumny
    page: str  # strona książki, z której powstaje grafika
    reason: FeatureReason
    quality: str


@dataclass
class AplusRun:
    book_dir: Path
    manifest: Manifest
    ideas: BookIdeas
    config: AppConfig
    market: MarketProfile
    banned: AplusBanned | None
    plan: AplusPlan
    color_page: bool
    quality: str
    feature_images: bool = False  # kolumny z grafikami z modelu (aplus.features.source)
    qa: bool = False  # kontrola grafik kolumn z modelu modelem z wizją (aplus.features.qa)
    # `--redo-feature`: kolumny (od 1) z nową grafiką; aktualne grafiki pozostałych zostają.
    redo_features: Sequence[int] = ()
    text_provider: TextProvider | None = None
    image_provider: ImageProvider | None = None
    vision: VisionProvider | None = None
    costs: CostTracker | None = None
    log: Callable[[str], None] = print
    # FR-29: tylko zapisane grafiki modelu z manifestu, niezależnie od modelu i jakości
    # w ustawieniach; kolumna bez zapisanej grafiki pokazuje stronę książki.
    saved_only: bool = False
    # Teksty, z których powstają banery; ustawia je `run()` przed grafikami.
    _banner_texts: AplusCopy = field(default_factory=AplusCopy, init=False, repr=False)

    @property
    def out(self) -> Path:
        return self.book_dir / APLUS_DIR

    @property
    def in_banners(self) -> bool:
        return self.plan.layout == "banners"

    def backdrop(self) -> BackdropMaker:
        """Tło banerów z modelu (układ `banners`), z dostawcami tego kroku."""
        return BackdropMaker(
            book_dir=self.book_dir,
            manifest=self.manifest,
            ideas=self.ideas,
            config=self.config,
            quality=self.quality,
            qa=self.qa,
            saved_only=self.saved_only,
            image_provider=self.image_provider,
            vision=self.vision,
            costs=self.costs,
            log=self.log,
        )

    def sentence(self) -> str:
        return banner_sentence(self.manifest, self.config, self.market)

    def facts(self) -> list[str]:
        texts = self.config.markets.texts_for(self.market.locale)
        if texts is None or not texts.listing:
            return []
        # Kolumna z motywem o druku jednostronnym przejmuje ten fakt: nakładka go nie powtarza.
        taken = {t.fact for t in self.themes() if t is not None}
        return fact_lines(
            book_facts(self.manifest, self.config),
            texts.listing,
            single_sided_fact="single_sided" not in taken,
        )

    def scenes(self) -> list[str]:
        """Co pokazuje każda kolumna, dla modelu tekstów: scena strony albo motyw z korzyścią;
        w układzie `banners` strony trzeciego banera (z nich są motywy w podtytule)."""
        if self.in_banners:
            return list(dict.fromkeys(self._page_scene(page) for page in self.plan.sheets))
        ideas = {i.id: i for i in self.ideas.pages}
        result = []
        for page, theme in zip(self.plan.features, self.themes(), strict=True):
            if theme is None:
                result.append(ideas[page.idea_id].scene if page.idea_id in ideas else page.name)
            else:
                result.append(
                    f"a photo of {theme.scene}; the page shows {self._page_scene(page)}. "
                    f"Write about this benefit: {theme.benefit}"
                )
        return result

    # --- Kolumny z grafikami z modelu ---

    def themes(self) -> list[AplusFeatureTheme | None]:
        """Motyw każdej kolumny (None: strona książki). Motywy z profilu wieku, w kolejności,
        bez tych, których warunek książka nie spełnia (np. druk jednostronny)."""
        count = len(self.plan.features)
        if not self.feature_images or "features" not in self.plan.modules:
            return [None] * count
        age = self.config.ages.get(self.manifest.input.age)
        if self.saved_only:
            by_key = {t.key: t for t in (age.aplus_features if age is not None else [])}
            saved = {e.column: by_key.get(e.theme) for e in self._saved_features()}
            return [saved.get(column) for column in range(1, count + 1)]
        single_sided = self.manifest.input.single_sided
        fitting = [
            t
            for t in (age.aplus_features if age is not None else [])
            if t.requires != "single_sided" or single_sided
        ]
        themes: list[AplusFeatureTheme | None] = list(fitting[:count])
        return themes + [None] * (count - len(themes))

    def _saved_features(self) -> list[AplusFeatureImage]:
        entries = self.manifest.aplus.feature_images if self.manifest.aplus else []
        return [e for e in entries if (self.book_dir / e.raw).is_file()]

    def theme_warnings(self) -> list[str]:
        if self.saved_only or not self.feature_images or "features" not in self.plan.modules:
            return []
        missing = sum(1 for t in self.themes() if t is None)
        if not missing:
            return []
        return [
            f"kolumny A+: za mało motywów dla wieku {self.manifest.input.age} (aplus_features w "
            f"ages.yaml): {missing} z {len(self.plan.features)} kolumn ze stronami książki"
        ]

    def color_column(self) -> int | None:
        """Kolumna (od 0) z pokolorowaną stroną: pierwsza ze stroną książki, nie z modelu."""
        if not self.color_page:
            return None
        return next((k for k, t in enumerate(self.themes()) if t is None), None)

    def _feature_prompt(self, theme: AplusFeatureTheme, page: ManifestPage) -> str:
        anchors = image_anchors(self.ideas.theme_anchors, self.manifest.input.characters or [])
        return FEATURE_PROMPT.format(
            scene=theme.scene.strip().rstrip("."),
            page_scene=self._page_scene(page),
            format=page_format(self.manifest.layout.trim_in),
            theme=(
                f" Props around the book may match its theme ({', '.join(anchors)})."
                if anchors
                else ""
            ),
        )

    def _feature_quality(self) -> str:
        return self.config.settings.aplus.features.image_quality or self.quality

    def _feature_sha(self, prompt: str, page: ManifestPage, quality: str) -> str:
        return _sha(
            [
                prompt,
                sha256_file(self.book_dir / f"{page.name}.png"),
                self.config.settings.models.image,
                quality,
            ]
        )

    def _feature_raw(self, column: int) -> Path:
        return self.out / RAW_DIR / f"features_{column}.png"

    def _cached_feature(
        self, column: int, theme: AplusFeatureTheme, page: ManifestPage
    ) -> AplusFeatureImage | None:
        if column in self.redo_features:
            return None
        if self.saved_only:
            return next((e for e in self._saved_features() if e.column == column), None)
        previous = self.manifest.aplus.feature_images if self.manifest.aplus else []
        prompt = self._feature_prompt(theme, page)
        for entry in previous:
            # Z --redo-feature jakość dotyczy tylko nowych grafik: inna niż poprzednio nie
            # może odnowić (płatnie) pozostałych kolumn.
            quality = entry.quality if self.redo_features else self._feature_quality()
            if (
                entry.column == column
                and entry.inputs_sha256 == self._feature_sha(prompt, page, quality)
                and (self.book_dir / entry.raw).is_file()
            ):
                return entry
        return None

    def _column_states(self) -> list[tuple[int, ManifestPage, AplusFeatureTheme]]:
        return [
            (k, page, theme)
            for k, (page, theme) in enumerate(
                zip(self.plan.features, self.themes(), strict=True), start=1
            )
            if theme is not None
        ]

    def _needs_check(self, cached: AplusFeatureImage) -> bool:
        """Zapisana grafika bez kontroli; --redo-feature nie rusza pozostałych kolumn."""
        return self.qa and cached.qa is None and not self.redo_features

    def _needs_work(self, column: int, theme: AplusFeatureTheme, page: ManifestPage) -> bool:
        cached = self._cached_feature(column, theme, page)
        return cached is None or self._needs_check(cached)

    def features_needed(self) -> bool:
        """Czy któraś kolumna potrzebuje grafiki z modelu albo kontroli (wywołanie API)."""
        return any(self._needs_work(k, theme, page) for k, page, theme in self._column_states())

    def features_need_vision(self) -> bool:
        return self.qa and self.features_needed()

    def feature_work(self) -> list[FeatureWork]:
        """Kolumny, które dostaną grafikę z modelu albo kontrolę zapisanej grafiki (plan, #90)."""
        work = []
        for k, page, theme in self._column_states():
            cached = self._cached_feature(k, theme, page)
            if cached is None:
                reason: FeatureReason = "redo" if k in self.redo_features else "new"
            elif self._needs_check(cached):
                reason = "check"
            else:
                continue
            work.append(FeatureWork(k, theme.label, page.name, reason, self._feature_quality()))
        return work

    def feature_tries(self) -> int:
        """Najwięcej grafik jednej kolumny: z kontrolą ponowienia po odrzuceniu."""
        return 1 + (self.config.settings.aplus.features.qa_max_retries if self.qa else 0)

    def color_target(self) -> ManifestPage | None:
        """Strona pokazana w kolorze: z banera „przed i po” albo z kolumny (`--color-page`)."""
        if self.in_banners:
            return self.plan.colored[0] if self.plan.colored else None
        column = self.color_column()
        return None if column is None else self.plan.features[column]

    def color_page_name(self) -> str | None:
        """Strona do pokolorowania, gdy trzeba ją zrobić (nie ma aktualnej)."""
        page = self.color_target()
        return None if page is None or not self.color_needed() else page.name

    # --- Nowe grafiki wybranych kolumn (--redo-feature) ---

    def redo_problems(self) -> list[str]:
        """Dlaczego wskazane kolumny nie mogą dostać nowej grafiki z modelu."""
        if not self.redo_features:
            return []
        if self.in_banners:
            return ["układ banners nie ma kolumn; wybierz --layout classic"]
        if "features" not in self.plan.modules:
            return ["aplus.modules nie ma modułu features"]
        if not self.feature_images:
            return ["kolumny pokazują strony książki; grafiki z modelu włącza --feature-images"]
        columns = [k for k, _, _ in self._column_states()]
        wrong = [str(k) for k in self.redo_features if k not in columns]
        if not wrong:
            return []
        available = ", ".join(map(str, columns)) or "żadna"
        return [f"bez grafiki z modelu: {', '.join(wrong)} (kolumny z modelu: {available})"]

    def extra_features(self) -> list[int]:
        """Kolumny spoza --redo-feature, które też potrzebują nowej grafiki."""
        return [
            k
            for k, page, theme in self._column_states()
            if k not in self.redo_features and self._needs_work(k, theme, page)
        ]

    def set_aside_features(self) -> list[Path]:
        """Stare grafiki wskazanych kolumn do `aplus/rejected/`; zwraca ich nowe ścieżki.

        Czyści też wynik kontroli w manifeście, który trzeba zapisać przed nowymi grafikami.
        Po przerwanym kroku wpis starej grafiki pasuje do nowego pliku, więc bez tego
        niesprawdzona grafika miałaby wynik poprzedniej.
        """
        for entry in self.manifest.aplus.feature_images if self.manifest.aplus else []:
            if entry.column in self.redo_features:
                entry.qa = None
        raws = [(k, self._feature_raw(k)) for k in self.redo_features]
        return [self._reject(k, raw) for k, raw in raws if raw.is_file()]

    def _check(self, theme: AplusFeatureTheme, page: ManifestPage, raw: Path) -> FeatureQAResult:
        """Kontrola grafiki kolumny modelem z wizją; koszt jak QA stron."""
        vision = self.vision
        assert vision is not None
        with (
            Image.open(self.book_dir / f"{page.name}.png") as book_page,
            Image.open(raw) as photo,
        ):
            result, usage = check_feature(
                vision,
                book_page,
                photo,
                theme,
                self._page_scene(page),
                self.manifest.layout.trim_in,
            )
        if self.costs is not None:
            self.costs.add("qa", vision.model, usage)
        return result

    def _reject(self, column: int, raw: Path) -> Path:
        """Grafika do `aplus/rejected/features_N_tryK.png`; nie nadpisuje wcześniejszych."""
        folder = self.out / REJECTED_DIR
        folder.mkdir(parents=True, exist_ok=True)
        tries = 1 + sum(1 for _ in folder.glob(f"features_{column}_try*.png"))
        while (target := folder / f"features_{column}_try{tries}.png").exists():
            tries += 1  # użytkownik usunął część wcześniejszych prób
        return raw.replace(target)

    def _feature_images(self, outcome: AplusOutcome) -> dict[int, Path]:
        """Grafiki kolumn z modelu (kolumna od 1 → plik). Z kontrolą (`qa`) odrzucona grafika
        powstaje ponownie, najwyżej `qa_max_retries` razy; kolumna bez dobrej grafiki dostaje
        stronę książki z ostrzeżeniem. Błąd krytyczny dostawcy przerywa krok."""
        result: dict[int, Path] = {}
        outcome.info.warnings += self.theme_warnings()
        for k, page, theme in self._column_states():
            fallback = f"kolumna {k} ({theme.label}): strona książki zamiast grafiki z modelu"
            cached = self._cached_feature(k, theme, page)
            if cached is not None and self._needs_check(cached):
                try:
                    verdict = self._check(theme, page, self.book_dir / cached.raw)
                except ProviderError as e:
                    if e.fatal:
                        raise
                    outcome.info.warnings.append(f"{fallback} (kontrola: {e})")
                    continue
                if verdict.passed:
                    cached = cached.model_copy(update={"qa": verdict})
                else:
                    self.log(
                        f"Kolumna {k}: kontrola odrzuciła zapisaną grafikę ({verdict.summary()})"
                    )
                    self._reject(k, self.book_dir / cached.raw)
                    cached = None
            if cached is not None:
                outcome.info.feature_images.append(cached)
                result[k] = self.book_dir / cached.raw
                continue
            entry = self._generate_feature(k, page, theme, fallback, outcome)
            if entry is not None:
                outcome.info.feature_images.append(entry)
                result[k] = self.book_dir / entry.raw
        return result

    def _generate_feature(
        self,
        column: int,
        page: ManifestPage,
        theme: AplusFeatureTheme,
        fallback: str,
        outcome: AplusOutcome,
    ) -> AplusFeatureImage | None:
        provider = self.image_provider
        assert provider is not None
        if FEATURE_ASPECT not in provider.supported_aspects():
            outcome.info.warnings.append(
                f"{fallback} ({provider.name} nie rysuje kwadratów {FEATURE_ASPECT})"
            )
            return None
        prompt = self._feature_prompt(theme, page)
        source = self.book_dir / f"{page.name}.png"
        quality = self._feature_quality()
        tries = 1 + (self.config.settings.aplus.features.qa_max_retries if self.qa else 0)
        reasons: list[str] = []
        for attempt in range(1, tries + 1):
            if self.costs is not None and self.costs.over_budget():
                outcome.budget_exceeded = True
                outcome.info.warnings.append(f"{fallback} (przekroczony limit kosztu)")
                return None
            self.log(
                f"Grafika kolumny {column} ({theme.label}, {provider.name}, {provider.model})"
                + (f", próba {attempt}" if attempt > 1 else "")
                + "…"
            )
            try:
                image = provider.generate(
                    ImageRequest(
                        prompt=prompt,
                        aspect=FEATURE_ASPECT,
                        quality=quality,
                        reference_image=source.read_bytes(),
                    )
                )
            except ProviderError as e:
                if e.fatal:
                    raise
                outcome.info.warnings.append(f"{fallback} ({e})")
                return None
            if self.costs is not None:
                self.costs.add("images", provider.model, image.usage)
            raw = self._feature_raw(column)
            raw.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(raw, image.png_bytes)
            verdict: FeatureQAResult | None = None
            if self.qa:
                try:
                    verdict = self._check(theme, page, raw)
                except ProviderError as e:
                    if e.fatal:
                        raise
                    outcome.info.warnings.append(f"{fallback} (kontrola: {e})")
                    return None
                if not verdict.passed:
                    reasons.append(verdict.summary())
                    self.log(f"Kolumna {column}: kontrola odrzuciła grafikę ({verdict.summary()})")
                    self._reject(column, raw)
                    continue
            return AplusFeatureImage(
                column=column,
                theme=theme.key,
                page=page.name,
                prompt=prompt,
                raw=raw.relative_to(self.book_dir).as_posix(),
                inputs_sha256=self._feature_sha(prompt, page, quality),
                model=provider.model,
                quality=quality,
                attempts=attempt,
                qa=verdict,
            )
        outcome.info.warnings.append(
            f"{fallback} (kontrola odrzuciła wszystkie próby: {tries}; ostatnio: {reasons[-1]}; "
            f"odrzucone w {APLUS_DIR}/{REJECTED_DIR}/)"
        )
        return None

    def _page_scene(self, page: ManifestPage) -> str:
        ideas = {i.id: i for i in self.ideas.pages}
        idea = ideas.get(page.idea_id)
        return self._shown(idea) if idea is not None else page.name

    def _shown(self, idea: PageIdea) -> str:
        """Scena do promptu obrazu, bez imion bohaterów (FR-27)."""
        scene = without_names(idea.scene, self.manifest.input.characters or [])
        return scene.strip().rstrip(".")

    def alt_images(self) -> list[tuple[str, str]]:
        """Grafiki, które dostają tekst alternatywny od modelu: (klucz `alt_key()`, co pokazuje
        grafika, po angielsku). Baner ma tekst z `aplus.logo_alt`, nie od modelu."""
        title = self.ideas.book.title
        result: list[tuple[str, str]] = []
        for name in self.plan.modules:
            if name in self.plan.skipped or name == "logo":
                continue
            if name == "header_fan":
                result.append(
                    (
                        name,
                        f'The front and back covers of the coloring book "{title}", lying flat '
                        "and fanned out on a plain background",
                    )
                )
            elif name == "header_pages":
                scenes = "; ".join(self._page_scene(p) for p in self.plan.sheets)
                result.append(
                    (
                        name,
                        f"{len(self.plan.sheets)} black-and-white inside pages of the coloring "
                        f"book, fanned out: {scenes}",
                    )
                )
            elif name == "overlay_facts":
                scenes = "; ".join(self._page_scene(p) for p in self.plan.strip)
                result.append(
                    (
                        name,
                        f"A row of {len(self.plan.strip)} black-and-white coloring pages from "
                        f"the book: {scenes}",
                    )
                )
            elif name == "features":
                color_column = self.color_column()
                for k, (page, theme) in enumerate(
                    zip(self.plan.features, self.themes(), strict=True), start=1
                ):
                    if theme is not None:
                        what = f"A photo of {theme.scene}; the page shows {self._page_scene(page)}"
                        result.append((alt_key(name, k), what))
                        continue
                    kind = (
                        "A coloring page from the book, colored in with crayons"
                        if color_column == k - 1
                        else "A black-and-white coloring page from the book"
                    )
                    result.append((alt_key(name, k), f"{kind}: {self._page_scene(page)}"))
            elif name == "banner_cover":
                result.append((name, f'The front cover of the coloring book "{title}"'))
            elif name == "banner_colored":
                scene = self._page_scene(self.plan.colored[0])
                what = "The same coloring page twice, as black-and-white line art and colored in"
                result.append((name, f"{what}: {scene}"))
            elif name == "banner_pages":
                what = f"{len(self.plan.sheets)} black-and-white coloring pages from the book"
                result.append((name, f"{what}: {'; '.join(self.scenes())}"))
            elif name == "comparison":
                for k, column in enumerate(self.plan.chart, start=1):
                    result.append(
                        (alt_key(name, k), f'The front cover of the coloring book "{column.title}"')
                    )
        return result

    def alt_keys(self) -> list[str]:
        """Klucze tekstów alternatywnych wszystkich grafik, z banerem."""
        logo = "logo" in self.plan.modules and "logo" not in self.plan.skipped
        return (["logo"] if logo else []) + [key for key, _ in self.alt_images()]

    def _with_logo_alt(self, copy: AplusCopy) -> AplusCopy:
        """Tekst alternatywny banera z `aplus.logo_alt`, chyba że plik tekstów ma własny."""
        logo_alt = self.config.settings.aplus.logo_alt
        if "logo" not in self.alt_keys() or not logo_alt or copy.alt.get("logo"):
            return copy
        return copy.model_copy(update={"alt": {"logo": logo_alt.strip(), **copy.alt}})

    def texts_state(self) -> str:
        """„edited”, „current” albo „new”: czy teksty trzeba napisać modelem."""
        previous = self.manifest.aplus
        path = self.out / TEXTS_FILE
        if not path.is_file() or previous is None:
            return "new"
        if previous.texts_sha256 is not None and sha256_file(path) != previous.texts_sha256:
            # Poprawiony plik z tekstami drugiego układu: brakujące pola pisze model.
            return "edited" if self._has_fields(load_texts(path)) else "new"
        return "current" if previous.texts_inputs_sha256 == self.texts_inputs() else "new"

    def _has_fields(self, copy: AplusCopy) -> bool:
        """Czy teksty mają pola tego układu."""
        if self.in_banners:
            return all(getattr(copy, name) is not None for name in BANNERS)
        classic = (copy.header_fan, copy.header_pages, copy.overlay_facts, copy.features)
        return any(texts is not None for texts in classic) or not banner_copies(copy)

    def texts_inputs(self) -> str:
        """Hash wejść tekstów tej książki (`texts_inputs_sha256`)."""
        extra: list[str] = []
        if self.in_banners:
            limits = self.config.settings.aplus.banners.limits
            extra = ["banners", self.sentence(), limits.model_dump_json()]
        return texts_inputs_sha256(
            self.ideas,
            self.facts(),
            self.scenes(),
            self.market,
            self.config,
            self.banned,
            self.alt_images(),
            extra,
        )

    def _saved_colors(self) -> list[AplusColorPage]:
        """Pokolorowane strony z manifestu, obu układów: plik strony jest ten sam."""
        info = self.manifest.aplus
        if info is None:
            return []
        entries = [info.color_page, info.banners.color_page if info.banners else None]
        return [entry for entry in entries if entry is not None]

    def _color_raw(self, page: ManifestPage) -> Path:
        return self.out / RAW_DIR / f"{page.name}_color.png"

    def _cached_color(self, page: ManifestPage) -> AplusColorPage | None:
        """Wpis aktualnej pokolorowanej strony (plik jest i strona się nie zmieniła)."""
        if not self._color_raw(page).is_file():
            return None
        page_sha = sha256_file(self.book_dir / f"{page.name}.png")
        return next(
            (
                entry
                for entry in self._saved_colors()
                if entry.page == page.name and (self.saved_only or entry.page_sha256 == page_sha)
            ),
            None,
        )

    def color_needed(self) -> bool:
        page = self.color_target()
        return page is not None and self._cached_color(page) is None

    # --- Pokolorowana strona ---

    def _color_page(
        self, outcome: AplusOutcome
    ) -> tuple[Path | None, AplusColorPage | None, str | None]:
        """Pokolorowana strona (plik, wpis) albo powód, dla którego jej nie ma."""
        page = self.color_target()
        if self.color_page and page is None and self.plan.features:
            outcome.info.warnings.append(
                "pokolorowana strona: wszystkie kolumny mają grafiki z modelu, pominięta"
            )
        if page is None:
            return None, None, None
        raw = self._color_raw(page)
        if (cached := self._cached_color(page)) is not None:
            return raw, cached, None
        if self.saved_only:
            return None, None, "brak zapisanej pokolorowanej strony"
        provider = self.image_provider
        assert provider is not None
        if self.costs is not None and self.costs.over_budget():
            outcome.budget_exceeded = True
            problem = "przekroczony limit kosztu: bez pokolorowanej strony"
            outcome.info.warnings.append(problem)
            return None, None, problem
        ideas = {i.id: i for i in self.ideas.pages}
        idea = ideas.get(page.idea_id)
        prompt = COLOR_PROMPT + (
            f"\nThe picture shows: {self._shown(idea)}." if idea is not None else ""
        )
        source = self.book_dir / f"{page.name}.png"
        aspect = self.config.formats[self.manifest.input.format].aspect
        self.log(f"Koloruję stronę {page.name} ({provider.name}, {provider.model})…")
        try:
            result = provider.generate(
                ImageRequest(
                    prompt=prompt,
                    aspect=aspect,
                    quality=self.quality,
                    reference_image=source.read_bytes(),
                )
            )
        except ProviderError as e:
            if e.fatal:
                raise
            problem = f"pokolorowana strona: {e}"
            outcome.info.warnings.append(problem)
            return None, None, problem
        if self.costs is not None:
            self.costs.add("images", provider.model, result.usage)
        raw.parent.mkdir(parents=True, exist_ok=True)
        write_bytes_atomic(raw, result.png_bytes)
        entry = AplusColorPage(
            page=page.name,
            prompt=prompt,
            raw=raw.relative_to(self.book_dir).as_posix(),
            page_sha256=sha256_file(source),
            model=provider.model,
            quality=self.quality,
        )
        return raw, entry, None

    # --- Grafiki ---

    def _file_info(self, saved: images.SavedImage) -> AplusFileInfo:
        return AplusFileInfo(
            path=saved.path.relative_to(self.book_dir).as_posix(),
            width=saved.width,
            height=saved.height,
            bytes=saved.bytes,
        )

    def _banner_style(self) -> banners.BannerStyle:
        """Czcionka tytułu okładki na rynku książki (FR-19): ma znaki jego języka."""
        cover = self.config.for_market(self.manifest.input.market).settings.cover
        return banners.BannerStyle(
            cover.title_font_path, cover.title_font_variation, self.config.settings.aplus.banners
        )

    def _drawn(self, copy: AplusCopy) -> list[str]:
        """Napisy banerów i ich czcionka, do hasha grafik."""
        style = self._banner_style()
        font = sha256_file(style.font_path) if style.font_path.is_file() else ""
        texts = [f"{n}:{b.headline}\n{b.subheadline}" for n, b in banner_copies(copy)]
        return [font, style.variation or "", *texts]

    def _protected(self) -> ProtectedNames:
        terms = self.manifest.ideas.protected_terms if self.manifest.ideas else []
        return ProtectedNames.from_config(self.config).with_terms(terms)

    def _drawing_problems(self, fields: Sequence[tuple[str, str]]) -> list[str]:
        """Dlaczego tekstów nie wolno albo nie da się narysować: chroniona nazwa (FR-21), znak,
        którego nie ma w czcionce."""
        problems = [f"chroniona nazwa w {p}" for p in self._protected().problems(fields)]
        path = self._banner_style().font_path
        for label, text in fields:
            if missing := missing_chars(path, text):
                problems.append(f"{label}: czcionka {path.name} nie ma znaków „{missing}”")
        return problems

    def _text_problems(self, copy: AplusCopy) -> list[str]:
        """Problemy tekstów od modelu poza samymi słowami, do ponowienia."""
        drawn = [
            (f"{name}.{part}", getattr(banner, part))
            for name, banner in banner_copies(copy)
            for part in ("headline", "subheadline")
        ]
        alts = [(f"alt.{key}", text) for key, text in copy.alt.items()]
        names = [f"chroniona nazwa w {p}" for p in self._protected().problems(alts)]
        return self._drawing_problems(drawn) + names

    def _draw_banner(
        self,
        name: str,
        canvas: Image.Image,
        front: Image.Image,
        color: Path | None,
        color_problem: str | None,
        page_image: Callable[[ManifestPage], Image.Image],
    ) -> Image.Image:
        """Jeden baner na swoim kadrze tła. Baner, którego nie da się zrobić, to `BannerError`
        z powodem: pozostałe powstają."""
        copy: BannerCopy | None = getattr(self._banner_texts, name)
        if copy is None:
            raise banners.BannerError("nie ma tekstów tego banera (teksty A+ nie powstały)")
        fields = [("haśle", copy.headline), ("drugim wierszu", copy.subheadline)]
        if problems := self._drawing_problems(fields):
            raise banners.BannerError(
                f"{'; '.join(problems)}. Popraw {APLUS_DIR}/{TEXTS_FILE} ({name})"
            )
        style, fan = self._banner_style(), self.config.settings.aplus.header_fan
        texts = (copy.headline, copy.subheadline, style, fan)
        if name == "banner_cover":
            return banners.cover_banner(canvas, front, *texts).image
        if name == "banner_pages":
            pages = [page_image(p) for p in self.plan.sheets]
            return banners.cards_banner(canvas, pages, *texts).image
        if color is None:
            raise banners.BannerError(color_problem or "brak pokolorowanej strony")
        page = page_image(self.plan.colored[0])
        with Image.open(color) as file:
            # Model zwraca swoje proporcje i rozmiar; obie karty mają pokazać tę samą stronę.
            colored = file.convert("RGB").resize(page.size, Image.Resampling.LANCZOS)
        return banners.cards_banner(canvas, [page, colored], *texts).image

    def _render(
        self,
        color: Path | None,
        generated: dict[int, Path],
        outcome: AplusOutcome,
        backdrop: Path | None = None,
        color_problem: str | None = None,
    ) -> None:
        """Wszystkie grafiki modułów (bez API), stare pliki z katalogu aplus/ znikają."""
        settings = self.config.settings.aplus
        cover = self.manifest.cover
        assert cover is not None and cover.files is not None
        assert cover.files.png is not None and cover.files.front is not None
        ext = settings.image_format
        self.out.mkdir(parents=True, exist_ok=True)
        for old in list(self.out.glob("*.jpg")) + list(self.out.glob("*.png")):
            old.unlink()
        with Image.open(self.book_dir / cover.files.png) as full:
            back, spine = images.cover_faces(full, cover.geometry)
        with Image.open(self.book_dir / cover.files.front) as front_file:
            front = front_file.convert("RGB")
        choice = images.pick_background([front, back], settings.header_fan.background)
        scene: Image.Image | None = None  # tło banerów z modelu zamiast jednolitego koloru
        if backdrop is not None:
            with Image.open(backdrop) as file:
                scene = file.convert("RGB")
        else:
            outcome.info.background = AplusBackgroundInfo(
                name=choice.name,
                rgb=choice.rgb,
                delta_e=choice.delta_e,
                darkened_steps=choice.darkened_steps,
                scores=choice.scores,
            )
        if scene is None and choice.delta_e < settings.header_fan.background.min_delta_e:
            outcome.info.warnings.append(
                f"tło {choice.name}: ΔE {choice.delta_e:g} poniżej progu "
                f"{settings.header_fan.background.min_delta_e:g} mimo przyciemnienia"
            )

        color_column = self.color_column()

        def page_image(page: ManifestPage) -> Image.Image:
            with Image.open(self.book_dir / f"{page.name}.png") as file:
                return file.convert("RGB")

        scale = settings.scale
        for index, name in enumerate(self.plan.modules, start=1):
            info = AplusModuleInfo(name=name, editor=EDITOR_MODULES[name])
            stem = self.out / f"{index:02d}_{name}"
            if name in self.plan.skipped:
                info.skipped = self.plan.skipped[name]
            elif name == "logo":
                logo = settings.logo_path
                assert logo is not None
                saved, logo_warnings = images.prepare_logo(
                    logo, stem.with_suffix(f".{ext}"), settings
                )
                info.files.append(self._file_info(saved))
                outcome.info.warnings += logo_warnings
            elif name == "header_fan":
                img = images.fan_header(
                    front,
                    back,
                    spine,
                    choice.rgb,
                    settings.header_fan,
                    images.scaled(images.HEADER_SIZE, scale),
                )
                saved = images.save_image(img, stem.with_suffix(f".{ext}"), settings)
                info.files.append(self._file_info(saved))
            elif name == "header_pages":
                img = images.pages_header(
                    [page_image(p) for p in self.plan.sheets],
                    choice.rgb,
                    settings.header_pages,
                    settings.header_fan,
                    images.scaled(images.HEADER_SIZE, scale),
                )
                saved = images.save_image(img, stem.with_suffix(f".{ext}"), settings)
                info.files.append(self._file_info(saved))
                info.pages = [p.name for p in self.plan.sheets]
            elif name == "overlay_facts":
                img = images.overlay_strip(
                    [page_image(p) for p in self.plan.strip],
                    choice.rgb,
                    settings.header_fan,
                    images.scaled(images.OVERLAY_SIZE, scale),
                    settings.overlay_facts,
                )
                saved = images.save_image(img, stem.with_suffix(f".{ext}"), settings)
                info.files.append(self._file_info(saved))
                info.pages = [p.name for p in self.plan.strip]
            elif name == "features":
                columns = settings.features.columns
                if columns == 4:
                    info.editor = FOUR_COLUMNS
                side = images.COLUMN_SIDE[columns] * scale
                for k, page in enumerate(self.plan.features, start=1):
                    if k in generated:
                        with Image.open(generated[k]) as model_image:
                            square = images.photo_square(model_image, side)
                    elif color is not None and color_column == k - 1:
                        with Image.open(color) as colored:
                            square = images.column_square(colored, side, settings.features.margin)
                    else:
                        square = images.column_square(
                            page_image(page), side, settings.features.margin
                        )
                    path = self.out / f"{index:02d}_features_{k}.{ext}"
                    info.files.append(self._file_info(images.save_image(square, path, settings)))
                info.pages = [p.name for p in self.plan.features]
            elif name in BANNERS:
                size = images.scaled(images.HEADER_SIZE, scale)
                if scene is None:
                    canvas = Image.new("RGB", size, choice.rgb)
                else:
                    zoom = settings.banners.crop
                    canvas = banners.crop_backdrop(scene, size, zoom, banners.CROPS[name])
                shown = {"banner_colored": self.plan.colored, "banner_pages": self.plan.sheets}
                info.pages = [p.name for p in shown.get(name, [])]
                # Zawsze JPG: PNG z malowanym tłem przekracza limit rozmiaru pliku A+.
                as_jpg = settings.model_copy(update={"image_format": "jpg"})
                try:
                    img = self._draw_banner(name, canvas, front, color, color_problem, page_image)
                    saved = images.save_image(img, stem.with_suffix(".jpg"), as_jpg)
                    info.files.append(self._file_info(saved))
                except (images.AplusImageError, FontError) as e:
                    info.error = str(e)
            outcome.info.modules.append(info)

    # --- Teksty ---

    def _texts(self, outcome: AplusOutcome) -> None:
        self._write_texts(outcome)
        info = outcome.info
        info.texts = self._with_logo_alt(info.texts)
        if outcome.texts_source == "brak":
            return
        # Grafiki od modelu sprawdza już AplusWriter; tu baner i pliki poprawione ręcznie.
        keys = self.alt_keys() if outcome.texts_source != "model" else ["logo"]
        keys = [k for k in keys if k in self.alt_keys()]
        for issue in alt_issues(info.texts, keys):
            hint = " (baner: ustaw aplus.logo_alt)" if "logo" in issue else ""
            info.warnings.append(f"teksty A+: {issue}{hint}")
        if self.in_banners and outcome.texts_source != "model":
            info.warnings += [f"teksty A+: {issue}" for issue in caption_issues(info.texts)]
            cover = info.texts.banner_cover
            if cover is not None and cover.subheadline not in ("", self.sentence()):
                info.warnings.append(
                    f"banner_cover: „{cover.subheadline}” to nie to samo co w manifeście "
                    f"(„{self.sentence()}”)"
                )

    def _edited_texts(self) -> AplusCopy | None:
        """Poprawiony ręcznie plik tekstów, któremu brakuje pól tego układu."""
        path = self.out / TEXTS_FILE
        previous = self.manifest.aplus
        if previous is None or previous.texts_sha256 is None or not path.is_file():
            return None
        return load_texts(path) if sha256_file(path) != previous.texts_sha256 else None

    def _write_texts(self, outcome: AplusOutcome) -> None:
        path = self.out / TEXTS_FILE
        state = self.texts_state()
        previous = self.manifest.aplus
        facts = self.facts()
        scenes = self.scenes()
        images = self.alt_images()
        inputs = self.texts_inputs()
        limits = self.config.settings.aplus.limits
        sizes = self.config.settings.aplus.banners.limits
        if state == "edited":
            copy = load_texts(path)
            outcome.texts_source = "poprawione ręcznie"
            outcome.info.texts_edited = True
            outcome.info.texts_sha256 = previous.texts_sha256 if previous else None
            outcome.info.texts_inputs_sha256 = previous.texts_inputs_sha256 if previous else None
            _, limit_warnings = apply_limits(copy, limits, sizes)
            outcome.info.warnings += [f"{w} (plik poprawiony ręcznie)" for w in limit_warnings]
            outcome.info.warnings += [
                f"teksty A+: {issue}" for issue in copy_issues(copy, self.banned)
            ]
            outcome.info.texts = copy
            return
        if state == "current" and previous is not None:
            outcome.texts_source = "zapisane"
            outcome.info.texts = previous.texts
            outcome.info.texts_sha256 = previous.texts_sha256
            outcome.info.texts_inputs_sha256 = previous.texts_inputs_sha256
            return
        kept = self._edited_texts()
        if kept is not None and previous is not None:  # poprawki zostają także po błędzie
            outcome.info.texts = kept
            outcome.info.texts_edited = True
            outcome.info.texts_sha256 = previous.texts_sha256
            outcome.info.texts_inputs_sha256 = previous.texts_inputs_sha256
        provider = self.text_provider
        assert provider is not None
        if self.costs is not None and self.costs.over_budget():
            outcome.budget_exceeded = True
            outcome.texts_source = "brak"
            outcome.info.warnings.append("przekroczony limit kosztu: teksty A+ nie powstały")
            return
        self.log(f"Piszę teksty A+ ({provider.name}, {provider.model})…")
        book = self.ideas.book
        writer = AplusWriter(provider, self.config)
        try:
            if self.in_banners:
                result = writer.write_banners(
                    self.market,
                    self.banned,
                    title=book.title,
                    subtitle=book.subtitle,
                    description=book.description,
                    audience=self._audience(),
                    sentence=self.sentence(),
                    scenes=scenes,
                    images=images,
                    check=self._text_problems,
                )
            else:
                result = writer.write(
                    self.market,
                    self.banned,
                    title=book.title,
                    subtitle=book.subtitle,
                    description=book.description,
                    audience=self._audience(),
                    facts=facts,
                    scenes=scenes,
                    images=images,
                )
        except ProviderError as e:
            if e.fatal:
                raise
            outcome.provider_error = e
            outcome.texts_source = "brak"
            outcome.info.warnings.append(f"teksty A+: {e}")
            return
        if self.costs is not None:
            self.costs.add("aplus", provider.model, result.usage)
        copy, limit_warnings = apply_limits(result.copy, limits, sizes)
        outcome.info.warnings += result.warnings + limit_warnings
        outcome.texts_source = "model"
        if kept is not None:
            copy = _filled(kept, copy)
        data = dump_texts(copy)
        write_bytes_atomic(path, data)
        outcome.info.texts = copy
        if kept is not None:  # dalej „poprawiony ręcznie”: suma z manifestu bez zmian
            return
        outcome.info.texts_sha256 = sha256_bytes(data)
        outcome.info.texts_inputs_sha256 = inputs

    def _audience(self) -> str:
        age = self.config.ages.get(self.manifest.input.age)
        return self.market.terms.age_phrase(age.age_range if age is not None else None)

    def _backdrop(self, outcome: AplusOutcome) -> AplusBackdrop | None:
        result = self.backdrop().make()
        outcome.info.warnings += result.warnings
        outcome.budget_exceeded = outcome.budget_exceeded or result.budget_exceeded
        return result.entry

    # --- Całość ---

    def run(self) -> AplusOutcome:
        previous = self.manifest.aplus
        info = AplusInfo(
            layout=self.plan.layout,
            created_at=datetime.now(UTC).isoformat(timespec="seconds"),
            modules=[],
            chart=self.plan.chart,
            warnings=list(self.plan.warnings),
            cost_usd=previous.cost_usd if previous is not None else 0.0,
        )
        outcome = AplusOutcome(info=info, written_images=False, texts_source="brak")
        spent_before = self.costs.spent if self.costs is not None else 0.0
        try:
            color, color_entry, color_problem = self._color_page(outcome)
            generated = self._feature_images(outcome)
            backdrop: Path | None = None
            drawn: list[str] = []
            # Płatne grafiki drugiego układu zostają w manifeście: powrót nic nie kosztuje.
            if self.in_banners:
                entry = self._backdrop(outcome)
                backdrop = None if entry is None else self.book_dir / entry.raw
                info.banners = AplusBannersInfo(backdrop=entry, color_page=color_entry)
                if previous is not None:
                    info.color_page = previous.color_page
                    info.feature_images = previous.feature_images
                # Napisy są na grafikach, więc teksty powstają przed nimi.
                self._texts(outcome)
                self._banner_texts = info.texts
                drawn = self._drawn(info.texts)
            else:
                info.color_page = color_entry
                info.banners = previous.banners if previous is not None else None
            sha = images_inputs_sha256(
                self.book_dir,
                self.manifest,
                self.plan,
                self.config,
                color,
                [generated[k] for k in sorted(generated)] + ([backdrop] if backdrop else []),
                drawn,
            )
            files_ok = previous is not None and all(
                (self.book_dir / f.path).is_file() for m in previous.modules for f in m.files
            )
            if previous is not None and previous.images_sha256 == sha and files_ok:
                info.modules = previous.modules
                info.background = previous.background
            else:
                self._render(color, generated, outcome, backdrop, color_problem)
                outcome.written_images = True
            info.images_sha256 = sha
            if not self.in_banners:
                self._texts(outcome)
        finally:
            spent = (self.costs.spent if self.costs is not None else 0.0) - spent_before
            info.cost_usd = round(info.cost_usd + spent, 6)
        if outcome.provider_error is not None or outcome.budget_exceeded or info.module_errors:
            info.status = "partial"
        write_bytes_atomic(
            self.book_dir / PREVIEW_FILE,
            render_preview(self.ideas.book.title, preview_modules(info, self.config)).encode(),
        )
        return outcome


# --- Podgląd -----------------------------------------------------------------------------------


def preview_modules(info: AplusInfo, config: AppConfig) -> list[PreviewModule]:
    """Moduły podglądu `aplus.html` z grafikami i polami w kolejności edytora."""
    limits = config.settings.aplus.limits
    texts = info.texts
    result: list[PreviewModule] = []
    for index, module in enumerate(info.modules, start=1):
        title = f"{index}. {module.editor}"
        note = ""
        fields: list[PreviewField] = []
        warnings = [line for line in (module.skipped, module.error) if line]
        if module.name == "logo":
            note = "Baner wydawcy, wspólny dla wszystkich książek. Bez pól tekstowych."
        elif module.name in ("header_fan", "header_pages"):
            header = getattr(texts, module.name) or HeaderCopy()
            note = "Mockup gotowej książki: wystarczy minimum tekstu, pola można zostawić puste."
            fields = [
                PreviewField("Nagłówek nad obrazem", header.headline, limits.header.headline),
                PreviewField("Nagłówek pod obrazem", header.subheadline, limits.header.headline),
                PreviewField(
                    "Tekst",
                    header.body,
                    limits.header.body,
                    hint="Najważniejsze słowa możesz pogrubić paskiem edytora.",
                ),
            ]
        elif module.name in BANNERS:
            note = (
                "Napisy są już na obrazie: wszystkie pola tekstowe modułu zostaw puste. Wklej "
                "tylko tekst alternatywny (ma te same napisy)."
            )
            if info.banners is not None and info.banners.backdrop is not None:
                note += " Tło jest z modelu obrazu."
        elif module.name == "overlay_facts":
            overlay = texts.overlay_facts or OverlayCopy()
            side = "prawa" if config.settings.aplus.overlay_facts.text_side == "right" else "lewa"
            note = (
                f"Wybierz jasną nakładkę (Light). Na komputerze Amazon kładzie ramkę z tekstem "
                f"na obrazie ({side} część jest pod nią pusta); na telefonie tekst jest pod "
                "obrazem."
            )
            fields = [
                PreviewField("Nagłówek", overlay.headline, limits.overlay.headline),
                PreviewField(
                    "Tekst: fakty z manifestu",
                    overlay_body(overlay.items),
                    limits.overlay.body,
                    hint="Wklej, zaznacz wszystkie wiersze i włącz listę numerowaną w pasku "
                    "edytora.",
                    lines=True,
                ),
            ]
        elif module.name == "features":
            features = texts.features
            note = "Obraz każdej kolumny to strona książki; teksty mówią o korzyściach."
            if info.feature_images:
                columns = ", ".join(str(f.column) for f in info.feature_images)
                note = (
                    f"Kolumny {columns} mają grafiki z modelu obrazu (motywy z profilu wieku), "
                    "pozostałe to strony książki. Przy wgrywaniu tych grafik zaznacz w bibliotece "
                    "grafik pole „AI-generated people”, bo pokazują dłonie z modelu."
                )
            if features is not None:
                fields = [
                    PreviewField(
                        "Nagłówek modułu", features.headline, limits.columns.module_headline
                    )
                ]
                for k, column in enumerate(features.columns, start=1):
                    fields += [
                        PreviewField(
                            f"Kolumna {k}: nagłówek", column.headline, limits.columns.headline
                        ),
                        PreviewField(f"Kolumna {k}: tekst", column.body, limits.columns.body),
                    ]
        elif module.name == "comparison":
            note = (
                "Tabelę układa się w KDP z numerów ASIN książek z Twojego konta; wiersze cech "
                "przepisz z tabeli niżej."
            )
        is_chart = module.name == "comparison"
        result.append(
            PreviewModule(
                title=title,
                note=note,
                images=module.files,
                fields=fields,
                chart=info.chart if is_chart else (),
                warnings=warnings,
                alts=[
                    texts.alt.get(alt_key(module.name, k), "")
                    for k in range(1, len(module.files) + 1)
                ],
                chart_alts=[
                    texts.alt.get(alt_key("comparison", k), "")
                    for k in range(1, len(info.chart) + 1)
                ]
                if is_chart
                else (),
                alt_limit=limits.alt_text,
            )
        )
    return result


def load_other_book(path: Path) -> tuple[Manifest, str]:
    """Manifest i tytuł innej książki do tabeli porównawczej."""
    data = json.loads((path / "manifest.json").read_text(encoding="utf-8"))
    manifest = Manifest.model_validate(data)
    ideas = json.loads((path / "ideas.json").read_text(encoding="utf-8"))
    return manifest, str(ideas["book"]["title"])
