"""Usługa `published` (FR-28): oznaczenie książki opublikowanej w KDP, bez wywołań API.

Polecenie `kdp-studio published` i przycisk „Opublikowano” w UI (UI-8) wołają te same
funkcje. Wpis `published` w manifeście czytają blokady innych kroków (`pipeline/published.py`).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from kdp_studio.config import AppConfig
from kdp_studio.models import BookMetadata
from kdp_studio.observability import log_event
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import Manifest, PublishedInfo
from kdp_studio.pipeline.published import (
    asin_errors,
    cover_path,
    file_sha,
    interior_path,
    normalize_asin,
    normalize_isbn,
    parse_date,
    product_url,
    title_warnings,
)
from kdp_studio.services.common import (
    Request,
    book_session,
    check_log_level,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.errors import DataError
from kdp_studio.services.progress import Progress, warn

_log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class PublishedRequest(Request):
    """Z `values` liczy się `log_level`. `isbn` i `date` None: przy nowym wpisie bez ISBN
    i z dzisiejszą datą, przy poprawce wartości z wpisu."""

    book: Path
    asin: str
    isbn: str | None = None
    date: str | None = None  # RRRR-MM-DD


@dataclass(frozen=True)
class PublishedResult:
    info: PublishedInfo
    corrected: bool  # książka już miała wpis
    url: str | None  # strona produktu; None, gdy rynek nie jest w konfiguracji


@dataclass(frozen=True)
class _Fields:
    asin: str
    isbn: str | None
    date: date | None


def _fields(request: PublishedRequest) -> _Fields:
    """ASIN, ISBN i data z żądania; wszystkie błędy naraz (DataError)."""
    asin = normalize_asin(request.asin)
    errors = asin_errors(asin)
    isbn = None
    if request.isbn is not None and request.isbn.strip():
        try:
            isbn = normalize_isbn(request.isbn)
        except ValueError as e:
            errors.append(str(e))
    published = None
    if request.date is not None and request.date.strip():
        try:
            published = parse_date(request.date)
        except ValueError as e:
            errors.append(str(e))
    if errors:
        raise DataError(errors)
    return _Fields(asin, isbn, published)


def url_of(config: AppConfig, info: PublishedInfo) -> str | None:
    market = config.markets.markets.get(info.market)
    return None if market is None else product_url(market.domain, info.asin)


def _pages_in_book(manifest: Manifest) -> int:
    """Strony wnętrza jak przy grzbiecie okładki: z `interior.pdf`, a bez niego z układu."""
    interior = manifest.interior
    return manifest.layout.pages_in_book if interior is None else interior.pages


def mark_published(
    config: AppConfig, request: PublishedRequest, progress: Progress
) -> PublishedResult:
    """Nowy wpis `published` albo poprawka istniejącego, pod blokadą książki.

    Poprawka bierze ASIN z żądania, ISBN i datę z żądania albo z wpisu, a sumy plików
    i liczbę stron od nowa (po wgraniu nowych plików do KDP); tytuł i podtytuł zostają, bo
    w KDP są zablokowane.
    """
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    fields = _fields(request)
    book = request.book
    open_book(book)  # brak książki to błąd jeszcze przed blokadą
    with book_session(book, level):
        writer = open_book(book)
        manifest = writer.manifest
        metadata = load_book_ideas(book).book
        previous = manifest.published
        if previous is not None and previous.market != manifest.input.market:
            previous = None  # wpis z innego rynku nie pasuje do książki
        info = PublishedInfo(
            asin=fields.asin,
            isbn=fields.isbn if fields.isbn or previous is None else previous.isbn,
            market=manifest.input.market,
            date=fields.date or (date.today() if previous is None else previous.date),
            title=metadata.title if previous is None else previous.title,
            subtitle=metadata.subtitle if previous is None else previous.subtitle,
            pages_in_book=_pages_in_book(manifest),
            interior_sha256=file_sha(interior_path(book)),
            cover_sha256=file_sha(cover_path(book, manifest)),
        )
        manifest.published = info
        writer.save()
        log_event(
            _log,
            logging.INFO,
            "published",
            asin=info.asin,
            isbn=info.isbn,
            market=info.market,
            date=info.date.isoformat(),
            corrected=previous is not None,
            interior=info.interior_sha256 is not None,
            cover=info.cover_sha256 is not None,
        )
        missing = []
        if info.interior_sha256 is None:
            missing.append(
                f"brak {INTERIOR_FILE}: program nie sprawdzi, czy wnętrze różni się od "
                "wgranego (wnętrze z Canvy?)"
            )
        if info.cover_sha256 is None:
            missing.append("brak cover.pdf: program nie sprawdzi, czy okładka różni się od wgranej")
        warn(progress, missing)
        warn(progress, title_warnings(manifest, metadata.title, metadata.subtitle))
    url = url_of(config, info)
    state = "poprawiony" if previous is not None else "zapisany"
    progress.info(
        f"Wpis publikacji {state}: ASIN {info.asin}"
        + (f", ISBN {info.isbn}" if info.isbn else "")
        + f", {info.date.isoformat()}, rynek {info.market}."
    )
    if url is not None:
        progress.info(f"Strona produktu: {url}")
    progress.info(
        "Od teraz tytuł i podtytuł są zablokowane, a nowa okładka i zmiana trybu druku "
        "wymagają --force."
    )
    return PublishedResult(info, previous is not None, url)


@dataclass(frozen=True, kw_only=True)
class UnpublishRequest(Request):
    """`published --remove`; z `values` liczy się `log_level`."""

    book: Path


def unmark_published(config: AppConfig, request: UnpublishRequest, progress: Progress) -> bool:
    """Zdejmuje wpis `published`; False, gdy książka go nie miała."""
    level = check_log_level(config, request.resolve(config).input.log_level)
    book = request.book
    open_book(book)
    with book_session(book, level):
        writer = open_book(book)
        previous = writer.manifest.published
        if previous is None:
            progress.info("Książka nie była oznaczona jako opublikowana.")
            return False
        writer.manifest.published = None
        writer.save()
        log_event(_log, logging.INFO, "unpublished", asin=previous.asin)
    progress.info(f"Zdjęto oznaczenie publikacji (ASIN {previous.asin}); blokady nie obowiązują.")
    return True


def warn_published(progress: Progress, manifest: Manifest, book: BookMetadata) -> None:
    """Każdy krok: tytuł i podtytuł z `ideas.json` różne od opublikowanych to ostrzeżenie."""
    warn(progress, title_warnings(manifest, book.title, book.subtitle))
