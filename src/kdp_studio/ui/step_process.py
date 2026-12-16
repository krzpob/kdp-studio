"""Proces kroku (FR-25, D11): woła usługę, która zapisuje książkę, jak CLI, tylko bez konsoli.

`python -m kdp_studio.ui.step_process` czyta ze stdin krok i żądanie usługi (JSON), a na
stdout pisze zdarzenia, po jednym obiekcie JSON w wierszu: PID, zdarzenia portu `Progress`,
na końcu wynik usługi albo jej wyjątek. Nieoczekiwany wyjątek trafia na stderr, czyli do
terminala z `kdp-studio ui`. Drugą stronę ma `step_runner`. Bez Streamlita: krok go nie
potrzebuje.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Protocol, TextIO

from pydantic import TypeAdapter

from kdp_studio.config import AppConfig
from kdp_studio.services.aplus import AplusRequest, AplusResult, aplus_book
from kdp_studio.services.common import read_config
from kdp_studio.services.cover import CoverRequest, CoverResult, cover_book
from kdp_studio.services.errors import AppError
from kdp_studio.services.finalize import FinalizeRequest, FinalizeResult, finalize_book
from kdp_studio.services.front_matter import (
    BelongsToRequest,
    FrontMatterRequest,
    FrontMatterResult,
    RemoveBelongsToResult,
    belongs_to_book,
    front_matter_book,
    remove_belongs_to_step,
)
from kdp_studio.services.ideas import RedoIdeasRequest, RedoIdeasResult, redo_ideas
from kdp_studio.services.images import ImagesRequest, ImagesResult, images_book
from kdp_studio.services.market_copy import MarketCopyRequest, MarketCopyResult, market_copy
from kdp_studio.services.new_book import NewBookRequest, NewBookResult, new_book
from kdp_studio.services.pages import AddPagesRequest, AddPagesResult, add_pages
from kdp_studio.services.progress import Progress


class StepResult(Protocol):
    @property
    def complete(self) -> bool:
        """False: krok nie zrobił wszystkiego (w CLI kod 2)."""
        ...


@dataclass(frozen=True)
class Step:
    """Usługa z typami żądania i wyniku, które przechodzą między procesami jako JSON."""

    request: type[Any]
    result: type[Any]
    service: Callable[[AppConfig, Any, Progress], StepResult]


# Kroki, które UI umie uruchomić; nazwy jak polecenia CLI.
STEPS = {
    "new-book": Step(NewBookRequest, NewBookResult, new_book),  # `ideas` nowej książki
    "ideas": Step(RedoIdeasRequest, RedoIdeasResult, redo_ideas),  # tylko `--redo`
    "images": Step(ImagesRequest, ImagesResult, images_book),
    "front-matter": Step(FrontMatterRequest, FrontMatterResult, front_matter_book),
    "belongs-to": Step(BelongsToRequest, FrontMatterResult, belongs_to_book),  # FR-14
    "belongs-to-remove": Step(BelongsToRequest, RemoveBelongsToResult, remove_belongs_to_step),
    "finalize": Step(FinalizeRequest, FinalizeResult, finalize_book),
    "cover": Step(CoverRequest, CoverResult, cover_book),
    "aplus": Step(AplusRequest, AplusResult, aplus_book),
    "market-copy": Step(MarketCopyRequest, MarketCopyResult, market_copy),  # FR-29
    "pages": Step(AddPagesRequest, AddPagesResult, add_pages),  # FR-32
}


def encode_job(step: str, request: object) -> str:
    """Treść stdin procesu kroku."""
    data = TypeAdapter(STEPS[step].request).dump_python(request, mode="json")
    return json.dumps({"step": step, "request": data})


@dataclass(frozen=True)
class EventWriter:
    """Zdarzenia dla UI. JSON bez znaków spoza ASCII, więc nie zależy od kodowania systemu."""

    stream: TextIO
    lock: threading.Lock

    def write(self, event: str, **fields: Any) -> None:
        line = json.dumps({"event": event, **fields})
        try:
            with self.lock:
                self.stream.write(f"{line}\n")
                self.stream.flush()
        except OSError:  # UI już nie działa, więc krok kończy się jak po Ctrl+C
            raise KeyboardInterrupt from None


class EventProgress:
    """Port `Progress` (D11), który zamienia postęp usługi na zdarzenia."""

    def __init__(self, events: EventWriter) -> None:
        self._events = events

    def step_started(self, step: str) -> None:
        pass  # UI wie, który krok uruchomił

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        self._events.write("step_finished", duration_s=duration_s, cost_usd=cost_usd)

    @contextmanager
    def track(self, label: str, total: int) -> Iterator[Callable[[], None]]:
        done = 0
        lock = threading.Lock()

        def advance() -> None:
            nonlocal done
            with lock:
                done += 1
                self._events.write("progress", label=label, done=done, total=total)

        self._events.write("progress", label=label, done=0, total=total)
        yield advance

    def info(self, message: str) -> None:
        self._events.write("message", level="info", text=message)

    def warning(self, message: str) -> None:
        self._events.write("message", level="warning", text=message)


def run_job(job: str, events: EventWriter) -> None:
    """Wykonuje krok z `encode_job()`. Wynik i wyjątek usługi to ostatnie zdarzenie."""
    # PID podaje sam proces: w venv na Windowsie `Popen.pid` to program startowy Pythona,
    # a w blokadzie książki jest PID z tego procesu.
    events.write("started", pid=os.getpid())
    data = json.loads(job)
    step = STEPS[data["step"]]
    try:
        request = TypeAdapter(step.request).validate_python(data["request"])
        result = step.service(read_config(), request, EventProgress(events))
    except AppError as e:
        events.write("error", type=type(e).__name__, errors=e.errors)
    else:
        events.write("result", data=TypeAdapter(step.result).dump_python(result, mode="json"))


def main() -> int:
    # Zdarzenia mają swój strumień, a przypadkowy `print` z biblioteki idzie do terminala.
    events = EventWriter(sys.stdout, threading.Lock())
    sys.stdout = sys.stderr
    # „Stop” działa jak Ctrl+C: usługa zdejmuje blokadę i sprząta pliki tymczasowe. Na
    # Windowsie proces ginie od razu i blokadę zdejmuje `close_dead_session()`.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        run_job(sys.stdin.read(), events)
    except KeyboardInterrupt:
        return 130  # jak w CLI
    return 0


if __name__ == "__main__":
    sys.exit(main())
