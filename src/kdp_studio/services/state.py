"""Stan książki do odczytu (D11, FR-25): manifest, pomysły i pliki na dysku w jednym obiekcie."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kdp_studio.models import BookIdeas, PageIdea
from kdp_studio.pipeline.book import LOCK_FILE, raw_path
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import Manifest, ManifestPage
from kdp_studio.services.common import load_book_ideas, open_book
from kdp_studio.services.errors import DataError


@dataclass(frozen=True)
class PageState:
    """Strona z manifestu z pomysłem i plikami; None znaczy, że pliku albo pomysłu nie ma."""

    info: ManifestPage
    idea: PageIdea | None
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
    interior: Path | None


def book_state(book: Path) -> BookState:
    """Stan książki z jej plików. Nic nie zapisuje i nie bierze blokady, więc działa też
    w trakcie kroku (manifest jest podmieniany atomowo, NFR-04).

    Brak albo błąd `manifest.json` to DataError. Błąd w `ideas.json`, który użytkownik może
    edytować, nie zasłania reszty książki: trafia do `ideas_errors`.
    """
    manifest = open_book(book).manifest
    ideas: BookIdeas | None = None
    ideas_errors: list[str] = []
    try:
        ideas = load_book_ideas(book)
    except DataError as e:
        ideas_errors = e.errors
    by_id = {} if ideas is None else {idea.id: idea for idea in ideas.pages}
    return BookState(
        path=book,
        busy=(book / LOCK_FILE).exists(),
        manifest=manifest,
        ideas=ideas,
        ideas_errors=ideas_errors,
        pages=[
            PageState(
                info=page,
                idea=by_id.get(page.idea_id),
                raw=_existing(raw_path(book, page)),
                final=_existing(book / f"{page.name}.png"),
            )
            for page in manifest.pages
        ],
        interior=_existing(book / INTERIOR_FILE),
    )


def _existing(path: Path) -> Path | None:
    return path if path.is_file() else None
