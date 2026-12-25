"""Stan książki do odczytu (D11, FR-25): manifest, pomysły, log i pliki na dysku."""

from __future__ import annotations

import json
import re
from collections import deque
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

from kdp_studio.models import BookIdeas, PageIdea
from kdp_studio.pipeline.aplus import APLUS_DIR
from kdp_studio.pipeline.aplus_models import AplusFeatureImage
from kdp_studio.pipeline.book import (
    LOCK_FILE,
    BookError,
    front_raw_path,
    parse_ideas,
    raw_path,
)
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import (
    MANIFEST_FILE,
    CopyrightPage,
    FrontPage,
    Manifest,
    ManifestPage,
    sha256_bytes,
    sha256_file,
)
from kdp_studio.pipeline.output import IDEAS_FILE, LOG_FILE, REJECTED_DIR
from kdp_studio.pipeline.published import (
    cover_path,
    interior_pages,
    interior_reminder,
    title_warnings,
)
from kdp_studio.services.common import open_book
from kdp_studio.services.errors import DataError


@dataclass(frozen=True)
class PageState:
    """Strona z manifestu z pomysłem i plikami; None znaczy, że pliku albo pomysłu nie ma."""

    info: ManifestPage
    idea: PageIdea | None
    raw: Path | None
    final: Path | None
    rejected: list[Path] = field(default_factory=list)  # próby odrzucone przez QA, od pierwszej


@dataclass(frozen=True)
class FeatureState:
    """Kolumna A+ z grafiką z modelu (FR-24, #80) i jej odrzucone albo odłożone próby."""

    info: AplusFeatureImage
    raw: Path | None
    rejected: list[Path]


@dataclass(frozen=True)
class FrontPageState:
    """Strona wstępna z manifestu (FR-14, FR-23) z plikami, jak `PageState`."""

    info: FrontPage | CopyrightPage
    raw: Path | None
    final: Path | None


@dataclass(frozen=True)
class BookState:
    path: Path
    busy: bool  # na książce pracuje inne uruchomienie (`BookLock`)
    manifest: Manifest
    ideas: BookIdeas | None
    ideas_errors: list[str]  # dlaczego nie ma `ideas`, np. błąd po ręcznej edycji pliku
    pages: list[PageState]
    front: list[FrontPageState]
    interior: Path | None
    warnings: list[str]  # błędy i ostrzeżenia zapisane w manifeście
    features: list[FeatureState] = field(default_factory=list)  # kolumny A+ z modelu
    # Suma odczytanego `ideas.json`: zapis poprawek (UI-5) sprawdza, że plik się nie zmienił.
    ideas_sha256: str | None = None

    def file(self, relative: str | None) -> Path | None:
        """Plik o ścieżce z manifestu (względem katalogu książki) albo None, gdy go nie ma."""
        return None if relative is None else _existing(self.path / relative)


@dataclass(frozen=True)
class BookSummary:
    """Pozycja listy książek: sam manifest, bez pomysłów i plików stron."""

    name: str  # nazwa katalogu książki
    busy: bool
    manifest: Manifest | None  # None, gdy nie da się go odczytać; powód jest w `errors`
    errors: list[str]


@dataclass(frozen=True)
class LogEvent:
    """Zdarzenie z `kdp-studio.log` (NFR-09)."""

    time: str  # ISO 8601, UTC
    level: str
    event: str
    fields: dict[str, Any]


WizardKey = Literal["ideas", "images", "front-matter", "finalize", "cover"]
WIZARD_STEPS: tuple[WizardKey, ...] = ("ideas", "images", "front-matter", "finalize", "cover")


@dataclass(frozen=True)
class WizardStep:
    """Krok kreatora nowej książki (FR-25 UI-6), odczytany z plików książki."""

    key: WizardKey  # nazwa kroku jak w `ui/step_process.STEPS`
    status: Literal["done", "todo", "skipped"]


def wizard_steps(manifest: Manifest, interior_pdf: bool = True) -> list[WizardStep]:
    """Kroki pomysły → grafiki → strony wstępne → finalize → okładka i ich stan.

    Krok jest zrobiony, gdy jego pliki są aktualne: nowa grafika strony cofa ją do `raw_ok`,
    więc finalize znów czeka. Strony wstępne i okładka, wyłączone w parametrach książki
    (`front_matter.enabled`, `cover.enabled`), są pominięte; strony wstępne także w książce
    bez właściciela praw (sprzed FR-23). `interior_pdf` to `interior.pdf` z settings.yaml.
    """
    inp = manifest.input
    pages = {page.status for page in manifest.pages}
    front = manifest.front_matter
    fronts = {page.status for page in front.pages()}
    with_front = bool(inp.copyright_owner) and bool(inp.front_matter and inp.front_matter.enabled)
    first = front.title if inp.first_page == "title" else front.belongs_to
    wanted = [first, front.instructions] if inp.instructions else [first]
    with_interior = interior_pdf and bool(inp.copyright_owner)
    with_cover = bool(inp.cover and inp.cover.enabled)
    done: dict[WizardKey, bool] = {
        "ideas": True,  # manifest powstaje w kroku pomysłów
        "images": pages <= {"raw_ok", "ok"},
        "front-matter": all(page is not None and page.status == "ok" for page in wanted),
        "finalize": pages | fronts == {"ok"}
        and (manifest.interior is not None or not with_interior),
        "cover": manifest.cover is not None and manifest.cover.status != "failed",
    }
    skipped: dict[WizardKey, bool] = {"front-matter": not with_front, "cover": not with_cover}
    return [
        WizardStep(
            key,
            "skipped" if skipped.get(key) else "done" if done[key] else "todo",
        )
        for key in WIZARD_STEPS
    ]


def current_step(steps: list[WizardStep]) -> WizardStep | None:
    """Pierwszy niezrobiony krok; None, gdy książka jest gotowa (A+ to osobny krok)."""
    return next((step for step in steps if step.status == "todo"), None)


@dataclass(frozen=True)
class KdpFile:
    """Plik do wgrania w KDP (FR-25, #156): `interior.pdf` albo `cover.pdf`."""

    path: Path | None  # None: pliku nie da się teraz pobrać, powód jest w `blocked`
    file_name: str  # nazwa pobranego pliku, np. `<katalog książki>_interior.pdf`
    blocked: str | None
    warnings: list[str] = field(default_factory=list)  # plik da się pobrać, ale uwaga


@dataclass(frozen=True)
class KdpFiles:
    interior: KdpFile
    cover: KdpFile


@dataclass(frozen=True)
class AplusFiles:
    """Grafiki A+ do wgrania w edytorze Amazona (FR-25, #175)."""

    files: list[KdpFile]  # w kolejności modułów; puste, gdy nie da się pobrać
    archive_name: str  # nazwa paczki, np. `<katalog książki>_aplus.zip`
    blocked: str | None
    warnings: list[str] = field(default_factory=list)


BUSY_FILE = "trwa krok tej książki, plik może być w połowie zapisu: pobierzesz go po kroku"


def kdp_files(book: Path, manifest: Manifest, *, running: bool = False) -> KdpFiles:
    """Gotowe pliki do KDP i dlaczego któregoś nie ma. Jak `book_state()`: nic nie zapisuje
    i nie bierze blokady. `running` to krok, o którym wie wołający, a blokady (`BookLock`)
    jeszcze nie widać; w trakcie kroku oba pliki są niedostępne."""
    busy = running or _busy(book)
    return KdpFiles(
        interior=_interior_file(book, manifest, busy), cover=_cover_file(book, manifest, busy)
    )


def aplus_files(book: Path, manifest: Manifest, *, running: bool = False) -> AplusFiles:
    """Grafiki modułów obecnego układu A+ (FR-24). Jak `kdp_files()`: nic nie zapisuje."""
    archive = download_name(book, "aplus.zip")

    def blocked(reason: str) -> AplusFiles:
        return AplusFiles(files=[], archive_name=archive, blocked=reason)

    if running or _busy(book):
        return blocked(BUSY_FILE)
    info = manifest.aplus
    if info is None:
        return blocked("brak A+ Content: zrób A+")
    files, warnings = [], []
    for module in info.modules:
        for image in module.files:
            path = book / image.path
            if path.is_file():
                name = download_name(book, path.name)
                files.append(KdpFile(path=path, file_name=name, blocked=None))
            else:
                warnings.append(f"brak pliku {image.path}: zrób A+ ponownie")
        if module.error is not None:
            warnings.append(f"nie powstał {module.name}: {module.error}")
    if not files:
        return blocked("brak grafik A+: zrób A+ ponownie")
    return AplusFiles(files=files, archive_name=archive, blocked=None, warnings=warnings)


def download_name(book: Path, file: str) -> str:
    """`<katalog>_<plik>`: w Pobranych nie ma kilku `interior.pdf`. Tylko litery, cyfry i `._-`."""
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", book.name).lstrip(".") or "ksiazka"
    return f"{stem}_{file}"


def _interior_file(book: Path, manifest: Manifest, busy: bool) -> KdpFile:
    name = download_name(book, INTERIOR_FILE)
    info = manifest.interior
    path = book / (INTERIOR_FILE if info is None else info.file)

    def blocked(reason: str) -> KdpFile:
        return KdpFile(path=None, file_name=name, blocked=reason)

    if busy:
        return blocked(BUSY_FILE)
    if info is None:
        if not manifest.input.copyright_owner:
            return blocked(
                f"książka bez właściciela praw autorskich (sprzed FR-23) nie ma {INTERIOR_FILE}: "
                "złóż wnętrze w Canvie według canva.md"
            )
        return blocked(f"brak {INTERIOR_FILE}: złóż książkę")
    if not path.is_file():
        return blocked(f"brak pliku {info.file}: złóż książkę ponownie")
    sha = _sha(path)
    if sha != info.sha256:
        return blocked(
            f"{info.file} różni się od zapisanego przy składaniu (zmieniony albo uszkodzony): "
            "złóż książkę ponownie"
        )
    warnings = []
    if any(page.status != "ok" for page in [*manifest.pages, *manifest.front_matter.pages()]):
        warnings.append(
            "strony zmieniły się po złożeniu książki: złóż ją ponownie, zanim wgrasz "
            f"{INTERIOR_FILE} do KDP"
        )
    published = manifest.published
    if published is not None and published.interior_sha256 not in (None, sha):
        warnings.append(_not_published(INTERIOR_FILE, published.asin))
    return KdpFile(path=path, file_name=name, blocked=None, warnings=warnings)


def _cover_file(book: Path, manifest: Manifest, busy: bool) -> KdpFile:
    path = cover_path(book, manifest)
    name = download_name(book, path.name)

    def blocked(reason: str) -> KdpFile:
        return KdpFile(path=None, file_name=name, blocked=reason)

    cover = manifest.cover
    if busy:
        return blocked(BUSY_FILE)
    if cover is None:
        return blocked("brak okładki: zrób okładkę")
    if cover.status == "failed":
        return blocked("okładka nie powstała: zrób ją od nowa")
    if not path.is_file():
        return blocked(f"brak pliku {path.name}: zrób okładkę od nowa")
    pages, book_pages = cover.geometry.get("pages_in_book"), interior_pages(manifest)
    if pages != book_pages:
        return blocked(
            f"okładka jest dla {pages} stron, książka ma {book_pages}: zrób okładkę od nowa"
        )
    warnings = []
    if cover.status == "qa_failed":
        why = "" if cover.qa is None or cover.qa.passed else f" ({cover.qa.summary()})"
        warnings.append(f"okładka nie przeszła QA{why}: obejrzyj ją przed wgraniem do KDP")
    published = manifest.published
    if published is not None and published.cover_sha256 not in (None, _sha(path)):
        warnings.append(_not_published(path.name, published.asin))
    return KdpFile(path=path, file_name=name, blocked=None, warnings=warnings)


def _not_published(file: str, asin: str) -> str:
    return (
        f"{file} różni się od wgranego do KDP przy publikacji (ASIN {asin}): "
        "to nie jest opublikowana wersja"
    )


def _sha(path: Path) -> str:
    """Suma pliku; ta sama wersja pliku (czas zmiany i rozmiar) nie jest czytana ponownie,
    bo UI pyta o nią przy każdym odświeżeniu strony."""
    stat = path.stat()
    return _cached_sha(str(path), stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=32)
def _cached_sha(path: str, mtime_ns: int, size: int) -> str:
    return sha256_file(Path(path))


def book_names(output_dir: Path) -> list[str]:
    """Katalogi książek w `output_dir`, alfabetycznie. Wystarczy plik manifestu, także
    uszkodzony: jego błąd pokaże dopiero `book_state()`."""
    if not output_dir.is_dir():
        return []
    return sorted(path.parent.name for path in output_dir.glob(f"*/{MANIFEST_FILE}"))


def book_list(output_dir: Path) -> list[BookSummary]:
    """Wszystkie książki z `book_names()`. Błąd jednego manifestu nie przerywa listy."""
    return [_summary(output_dir / name) for name in book_names(output_dir)]


def book_state(book: Path) -> BookState:
    """Stan książki z jej plików. Nic nie zapisuje i nie bierze blokady, więc działa też
    w trakcie kroku (manifest jest podmieniany atomowo, NFR-04).

    Brak albo błąd `manifest.json` to DataError. Błąd w `ideas.json`, który użytkownik może
    edytować, nie zasłania reszty książki: trafia do `ideas_errors`.
    """
    manifest = open_book(book).manifest
    ideas, ideas_errors, ideas_sha256 = _ideas(book)
    by_id = {} if ideas is None else {idea.id: idea for idea in ideas.pages}
    return BookState(
        path=book,
        busy=_busy(book),
        manifest=manifest,
        ideas=ideas,
        ideas_errors=ideas_errors,
        pages=[
            PageState(
                info=page,
                idea=by_id.get(page.idea_id),
                raw=_existing(raw_path(book, page)),
                final=_existing(book / f"{page.name}.png"),
                rejected=tries(book / REJECTED_DIR, page.name),
            )
            for page in manifest.pages
        ],
        front=[
            FrontPageState(
                info=page,
                raw=_existing(front_raw_path(book, page.name)),
                final=_existing(book / f"{page.name}.png"),
            )
            for page in manifest.front_matter.pages()
        ],
        interior=_existing(book / INTERIOR_FILE),
        warnings=_warnings(manifest) + _published_warnings(book, manifest, ideas),
        ideas_sha256=ideas_sha256,
        features=[
            FeatureState(
                info=entry,
                raw=_existing(book / entry.raw),
                rejected=tries(book / APLUS_DIR / REJECTED_DIR, f"features_{entry.column}"),
            )
            for entry in _feature_images(manifest)
        ],
    )


def _feature_images(manifest: Manifest) -> list[AplusFeatureImage]:
    """Grafiki kolumn z modelu. Układ `banners` nie ma kolumn: wpisy z wcześniejszego układu
    `classic` czekają w manifeście na powrót do niego."""
    info = manifest.aplus
    return info.feature_images if info is not None and info.layout == "classic" else []


def _ideas(book: Path) -> tuple[BookIdeas | None, list[str], str | None]:
    """Pomysły, błędy pliku i suma tych samych bajtów, które przeczytał model."""
    path = book / IDEAS_FILE
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None, [f"brak {path}"], None
    try:
        return parse_ideas(data, path.name), [], sha256_bytes(data)
    except BookError as e:
        return None, e.errors, sha256_bytes(data)


def tries(folder: Path, name: str) -> list[Path]:
    """Pliki `<name>_tryN.png` w kolejności prób (`try10` po `try9`)."""
    pattern = re.compile(rf"{re.escape(name)}_try(\d+)\.png")
    found = []
    for path in folder.glob(f"{name}_try*.png") if folder.is_dir() else []:
        match = pattern.fullmatch(path.name)
        if match is not None:
            found.append((int(match.group(1)), path))
    return [path for _, path in sorted(found)]


def recent_events(book: Path, limit: int) -> list[LogEvent]:
    """Ostatnie zdarzenia z logu książki, od najnowszego; bez pliku lista jest pusta.

    Wiersz, który nie jest zdarzeniem (np. właśnie dopisywany przez trwający krok), wypada.
    """
    try:
        with (book / LOG_FILE).open(encoding="utf-8", errors="replace") as log:
            lines = deque(log, maxlen=limit)
    except FileNotFoundError:
        return []
    events = [_log_event(line) for line in reversed(lines)]
    return [event for event in events if event is not None]


def _summary(book: Path) -> BookSummary:
    manifest: Manifest | None = None
    errors: list[str] = []
    try:
        manifest = open_book(book).manifest
    except DataError as e:
        errors = e.errors
    return BookSummary(name=book.name, busy=_busy(book), manifest=manifest, errors=errors)


def _busy(book: Path) -> bool:
    return (book / LOCK_FILE).exists()


def _log_event(line: str) -> LogEvent | None:
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    data.pop("logger", None)  # nazwa modułu nic nie mówi użytkownikowi
    time, level, event = (str(data.pop(key, "")) for key in ("ts", "level", "event"))
    return LogEvent(time=time, level=level, event=event, fields=data)


def _warnings(manifest: Manifest) -> list[str]:
    lines = [] if manifest.error is None else [manifest.error]
    lines += [f"{p.name}: {p.error}" for p in manifest.front_matter.pages() if p.error]
    lines += [f"{p.name}: {p.error}" for p in manifest.pages if p.error]
    cover = manifest.cover
    if cover is not None:
        # Błąd wywołania QA (`qa_error`) jest już w `cover.warnings`, odrzucenie nie.
        problems = [cover.error] if cover.error else []
        if cover.qa is not None and not cover.qa.passed:
            problems.append(f"odrzucona przez QA ({cover.qa.summary()})")
        lines += [f"okładka: {line}" for line in [*problems, *cover.warnings]]
    aplus = manifest.aplus
    if aplus is not None:
        problems = [aplus.error] if aplus.error else []
        problems += [f"nie powstał {line}" for line in aplus.module_errors]
        lines += [f"A+: {line}" for line in [*problems, *aplus.warnings]]
    return lines


def _published_warnings(book: Path, manifest: Manifest, ideas: BookIdeas | None) -> list[str]:
    """Opublikowana książka (FR-28): tytuł różny od opublikowanego, wnętrze do wgrania."""
    lines = [] if ideas is None else title_warnings(manifest, ideas.book.title, ideas.book.subtitle)
    reminder = interior_reminder(book, manifest)
    return lines if reminder is None else [*lines, reminder]


def _existing(path: Path) -> Path | None:
    return path if path.is_file() else None
