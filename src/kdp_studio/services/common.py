"""Wspólne części usług (D11): żądanie od adaptera, sesja książki i wczytanie jej plików."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from kdp_studio.book_input import BookInput, Resolved, resolve_input
from kdp_studio.config import AppConfig, ConfigError, LogLevel, load_config
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import LOG_LEVELS, book_log, log_event
from kdp_studio.pipeline.book import BookError, BookLock, load_ideas, lock_pid
from kdp_studio.pipeline.manifest import ManifestError, ManifestLayout, ManifestWriter
from kdp_studio.pipeline.postprocess import PageGeometry, page_margin_in
from kdp_studio.services.errors import AppError, BookBusyError, DataError

_log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class Request:
    """Częściowe wejście od adaptera (flagi CLI, formularz UI); None znaczy „nie podano”.

    `names` to nazwy pól w komunikatach, gdy różnią się od domyślnej flagi klucza (FR-20).
    """

    values: BookInput = field(default_factory=BookInput)
    names: dict[str, str] = field(default_factory=dict)

    def resolve(self, config: AppConfig) -> Resolved:
        """Skuteczne wartości. Dla gotowej książki usługa bierze z nich tylko podane
        (`Resolved.given()`), bo resztę trzyma manifest."""
        return resolve_input(self.values, None, config, self.names)


def read_config() -> AppConfig:
    """Konfiguracja programu; zły albo brakujący plik to DataError."""
    try:
        return load_config()
    except ConfigError as e:
        raise DataError([str(e)]) from e


@contextmanager
def book_session(target: Path, log_level: LogLevel) -> Iterator[None]:
    """Blokada katalogu książki na czas kroku (FR-17); zajęty katalog to BookBusyError.

    Na ten sam czas logi trafiają do `kdp-studio.log` w katalogu książki (NFR-09). Adapter
    pokazuje wyjątek dopiero po zamknięciu logu, dlatego jego treść zapisuje sesja.
    """
    lock = BookLock(target)
    try:
        lock.acquire()
    except BookError as e:
        raise BookBusyError(e.errors) from e
    try:
        with book_log(target, log_level):
            try:
                yield
            except AppError as e:
                for line in e.errors:
                    log_event(_log, logging.ERROR, "error", message=line)
                raise
    finally:
        lock.release()


def close_dead_session(target: Path, pid: int) -> bool:
    """Zdejmuje blokadę, którą zostawił zakończony proces `pid`, i zapisuje to w logu książki.

    Zabity proces nie wychodzi z `book_session()` (na Windowsie każde przerwanie z zewnątrz
    to zabicie). Woła to tylko ten, kto uruchomił proces i doczekał się jego końca. Blokada
    innego procesu zostaje; wynik mówi, czy było co zdejmować.
    """
    if lock_pid(target) != pid:
        return False
    with book_log(target, "info"):
        log_event(_log, logging.WARNING, "step_killed", pid=pid)
    BookLock(target).release()
    return True


def check_log_level(config: AppConfig, level: str | None) -> LogLevel:
    value = config.settings.log_level if level is None else level
    if value == "debug":
        return "debug"
    if value == "info":
        return "info"
    raise DataError([f"--log-level: dozwolone {', '.join(LOG_LEVELS)} (podano '{value}')"])


def open_book(target: Path) -> ManifestWriter:
    try:
        return ManifestWriter.load(target)
    except ManifestError as e:
        raise DataError([str(e)]) from e


def load_book_ideas(target: Path) -> BookIdeas:
    try:
        return load_ideas(target)
    except BookError as e:
        raise DataError(e.errors) from e


def book_layout(config: AppConfig, spec: BookSpec) -> tuple[ManifestLayout, PageGeometry]:
    settings = config.settings
    fmt = config.formats[spec.format]
    margin_in = page_margin_in(fmt, settings.kdp_margins, spec.pages_in_book)
    gutter_in = settings.kdp_margins.gutter_in(spec.pages_in_book)
    assert gutter_in is not None  # FR-02 odrzuca książki grubsze niż tabela marginesów
    layout = ManifestLayout(
        trim_in=fmt.trim_in,
        page_px=fmt.page_px,
        dpi=fmt.dpi,
        pages_in_book=spec.pages_in_book,
        gutter_in=gutter_in,
        margin_in=margin_in,
    )
    return layout, PageGeometry.for_format(fmt, margin_in)
