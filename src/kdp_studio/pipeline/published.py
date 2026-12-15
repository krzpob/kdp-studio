"""FR-28: opublikowana książka. Postać ASIN i ISBN oraz blokady kroków, bez API i bez zapisu.

Po publikacji w KDP tytuł, podtytuł, autor, ISBN, język i rozmiar są zablokowane; okładkę,
wnętrze, opis, słowa kluczowe i cenę można zmienić. Te funkcje czytają wpis `published`
z manifestu, więc blokady działają tak samo z terminala (CLI) i z UI.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path

from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import Manifest, PublishedInfo, sha256_file

ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
COVER_PDF = "cover/cover.pdf"  # gdy manifest nie ma `cover.files`
_ISBN_SEPARATORS = re.compile(r"[\s-]")


def asin_errors(value: str) -> list[str]:
    """ASIN to 10 wielkich liter i cyfr (`B0…` albo ISBN-10 książki); tylko postać."""
    if ASIN_RE.fullmatch(value):
        return []
    return [f"--asin: 10 wielkich liter i cyfr, np. B0ABCDEFGH (podano '{value}')"]


def normalize_asin(value: str) -> str:
    return value.strip().upper()


def _isbn10_ok(digits: str) -> bool:
    total = 0
    for i, char in enumerate(digits):
        value = 10 if char == "X" and i == 9 else int(char)
        total += (10 - i) * value
    return total % 11 == 0


def _isbn13_check(first12: str) -> str:
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(first12))
    return str((10 - total % 10) % 10)


def normalize_isbn(value: str) -> str:
    """ISBN-13 bez łączników z ISBN-13 albo ISBN-10 (z łącznikami lub bez); ValueError
    z komunikatem, gdy postać albo suma kontrolna się nie zgadza."""
    digits = _ISBN_SEPARATORS.sub("", value).upper()
    if re.fullmatch(r"\d{9}[\dX]", digits):
        if not _isbn10_ok(digits):
            raise ValueError(f"--isbn: zła cyfra kontrolna ISBN-10 '{value}'")
        first12 = "978" + digits[:9]
        return first12 + _isbn13_check(first12)
    if re.fullmatch(r"\d{13}", digits):
        if not digits.startswith(("978", "979")):
            raise ValueError(f"--isbn: ISBN-13 zaczyna się od 978 albo 979 (podano '{value}')")
        if _isbn13_check(digits[:12]) != digits[12]:
            raise ValueError(f"--isbn: zła cyfra kontrolna ISBN-13 '{value}'")
        return digits
    raise ValueError(f"--isbn: podaj ISBN-13 albo ISBN-10, z łącznikami lub bez (podano '{value}')")


def parse_date(value: str) -> date:
    """Data publikacji RRRR-MM-DD; ValueError z komunikatem."""
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise ValueError(f"--date: podaj datę RRRR-MM-DD (podano '{value}')") from None


def product_url(domain: str, asin: str) -> str:
    """Strona produktu na rynku książki."""
    return f"https://{domain}/dp/{asin}"


def interior_path(book_dir: Path) -> Path:
    return book_dir / INTERIOR_FILE


def cover_path(book_dir: Path, manifest: Manifest) -> Path:
    cover = manifest.cover
    if cover is not None and cover.files is not None:
        return book_dir / cover.files.pdf
    return book_dir / COVER_PDF


def interior_pages(manifest: Manifest) -> int:
    """Strony wnętrza jak przy grzbiecie okładki: z `interior.pdf`, a bez niego z układu."""
    interior = manifest.interior
    return manifest.layout.pages_in_book if interior is None else interior.pages


def file_sha(path: Path) -> str | None:
    return sha256_file(path) if path.is_file() else None


def _label(published: PublishedInfo) -> str:
    return f"książka jest opublikowana w KDP (ASIN {published.asin}, rynek {published.market})"


def title_warnings(manifest: Manifest, title: str, subtitle: str) -> list[str]:
    """Tytuł i podtytuł z `ideas.json` różne od opublikowanych (ręczna zmiana pliku)."""
    published = manifest.published
    if published is None:
        return []
    lines = []
    if title != published.title:
        lines.append(
            f"tytuł w ideas.json („{title}”) różni się od opublikowanego "
            f"(„{published.title}”): w KDP tytułu nie zmienisz, przywróć go w ideas.json"
        )
    if subtitle != published.subtitle:
        lines.append(
            f"podtytuł w ideas.json („{subtitle}”) różni się od opublikowanego "
            f"(„{published.subtitle}”): w KDP podtytułu nie zmienisz, przywróć go w ideas.json"
        )
    return lines


def metadata_errors(manifest: Manifest, old: tuple[str, str], new: tuple[str, str]) -> list[str]:
    """Zapis metadanych (UI-5): zmiana tytułu albo podtytułu opublikowanej książki to błąd.
    Zmiana z powrotem na opublikowane wartości przechodzi."""
    published = manifest.published
    if published is None:
        return []
    errors = []
    for label, before, after, locked in (
        ("tytuł", old[0], new[0], published.title),
        ("podtytuł", old[1], new[1], published.subtitle),
    ):
        if after != before and after != locked:
            errors.append(
                f"{label}: {_label(published)}, a KDP nie pozwala go zmienić "
                f"(opublikowany: „{locked}”); inny {label} to nowa książka"
            )
    return errors


def cover_errors(
    manifest: Manifest,
    title: str,
    subtitle: str,
    pages_in_book: int,
    *,
    force: bool,
    force_name: str = "--force",
) -> list[str]:
    """Blokada okładki: bez `--force` zawsze; z `--force` tylko z opublikowanym tytułem,
    podtytułem i liczbą stron (grzbiet)."""
    published = manifest.published
    if published is None:
        return []
    if not force:
        return [
            f"{_label(published)}, a jej okładka jest już wgrana; nowa okładka wymaga "
            f"{force_name}, a potem wgrania nowego cover.pdf do KDP"
        ]
    errors = []
    if (title, subtitle) != (published.title, published.subtitle):
        errors.append(
            f"{_label(published)}: okładka musi mieć opublikowany tytuł i podtytuł "
            f"(„{published.title}”, „{published.subtitle}”), a ideas.json ma "
            f"(„{title}”, „{subtitle}”); przywróć je w ideas.json ({force_name} tego nie omija)"
        )
    if pages_in_book != published.pages_in_book:
        errors.append(
            f"{_label(published)}: wnętrze ma {pages_in_book} stron, a przy publikacji miało "
            f"{published.pages_in_book}; grzbiet okładki by się nie zgadzał "
            f"({force_name} tego nie omija)"
        )
    return errors


def sided_errors(manifest: Manifest, *, force: bool, force_name: str = "--force") -> list[str]:
    """Blokada zmiany trybu druku: zmienia liczbę stron, grzbiet i okładkę."""
    published = manifest.published
    if published is None or force:
        return []
    return [
        f"{_label(published)}: zmiana trybu druku zmienia liczbę stron, grzbiet i okładkę, "
        "a KDP sprawdza książkę od nowa przy zmianie liczby stron o ponad 10%; "
        f"jeśli naprawdę chcesz, dodaj {force_name}"
    ]


def interior_reminder(book_dir: Path, manifest: Manifest) -> str | None:
    """Przypomnienie, gdy `interior.pdf` różni się od wgranego do KDP."""
    published = manifest.published
    if published is None:
        return None
    current = file_sha(interior_path(book_dir))
    if current is None or current == published.interior_sha256:
        return None
    return (
        f"{INTERIOR_FILE} różni się od wgranego przy publikacji (ASIN {published.asin}): "
        f"wgraj nowy plik do KDP, a potem zapisz go: kdp-studio published {book_dir} "
        f"--asin {published.asin}"
    )


def pages_reminder(manifest: Manifest) -> str | None:
    """Kroki zmieniające strony opublikowanej książki (`images --redo`, `ideas --redo`)."""
    published = manifest.published
    if published is None:
        return None
    return (
        f"{_label(published)}: zmienione strony trafią do {INTERIOR_FILE} po finalize; "
        "potem wgraj nowe wnętrze do KDP"
    )
