"""Kroki uruchomione z UI (FR-25): proces kroku, jego postęp, „Stop” i wynik. Bez Streamlita."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import TypeAdapter

from kdp_studio.services.common import close_dead_session
from kdp_studio.services.errors import AppError
from kdp_studio.ui.step_process import STEPS, StepResult, encode_job

COMMAND = (sys.executable, "-m", "kdp_studio.ui.step_process")
STOP_GRACE_S = 5.0  # tyle krok ma na posprzątanie po „Stop”, potem proces jest zabijany
ERRORS = {error.__name__: error for error in AppError.__subclasses__()}


@dataclass(frozen=True)
class Message:
    level: Literal["info", "warning"]
    text: str


@dataclass(frozen=True)
class Part:
    """Praca policzona portem `Progress`, np. obróbka 3 z 24 stron."""

    label: str
    done: int
    total: int


@dataclass(frozen=True)
class Interrupted:
    """Proces skończył się bez wyniku usługi: po „Stop” albo przez awarię."""

    stopped: bool
    exit_code: int


Outcome = StepResult | AppError | Interrupted


class StepRun:
    """Jeden przebieg kroku.

    Postęp zapisuje tylko wątek, który czyta zdarzenia. `outcome` ustawia na końcu, gdy
    procesu już nie ma, a książka nie ma jego blokady; potem przebieg się nie zmienia.
    """

    def __init__(self, book: Path, step: str, process: subprocess.Popen[str]) -> None:
        self.book = book
        self.step = step
        self.messages: list[Message] = []
        self.part: Part | None = None
        self.duration_s: float | None = None
        self.cost_usd: float | None = None
        self.stopping = False
        self.outcome: Outcome | None = None
        self._process = process
        self._pid: int | None = None
        self._reply: StepResult | AppError | None = None
        self._thread = threading.Thread(target=self._follow, daemon=True)
        self._thread.start()

    @property
    def running(self) -> bool:
        return self.outcome is None

    def stop(self) -> None:
        """Kończy proces; to, co krok już zapisał, zostaje (FR-17). Wraca od razu."""
        if self.stopping or not self.running:
            return
        self.stopping = True
        self._process.terminate()
        kill = threading.Timer(STOP_GRACE_S, self._process.kill)
        kill.daemon = True
        kill.start()

    def wait(self, timeout: float | None = None) -> None:
        """Czeka na koniec kroku."""
        self._thread.join(timeout)

    def _follow(self) -> None:
        try:
            # Wyjście z `with` zamyka strumień (po złym zdarzeniu kończy to krok) i czeka
            # na koniec procesu.
            with self._process as process:
                assert process.stdout is not None
                for line in process.stdout:
                    self._receive(line)
        finally:
            if self._pid is not None:
                with suppress(OSError):  # zostanie blokada, a strona powie, jak ją usunąć
                    close_dead_session(self.book, self._pid)
            reply = self._reply
            if reply is None:
                self.outcome = Interrupted(self.stopping, self._process.returncode)
            else:
                self.outcome = reply

    def _receive(self, line: str) -> None:
        try:
            event = json.loads(line)
        except ValueError:
            return  # ucięty wiersz zabitego procesu albo tekst z biblioteki w C
        match event:
            case {"event": "started", "pid": int(pid)}:
                self._pid = pid
            case {"event": "progress", "label": label, "done": done, "total": total}:
                self.part = Part(label, done, total)
            case {"event": "message", "level": level, "text": text}:
                self.messages.append(Message(level, text))
            case {"event": "step_finished", "duration_s": duration_s, "cost_usd": cost_usd}:
                self.duration_s, self.cost_usd = duration_s, cost_usd
            case {"event": "result", "data": data}:
                self._reply = TypeAdapter(STEPS[self.step].result).validate_python(data)
            case {"event": "error", "type": name, "errors": errors}:
                self._reply = ERRORS[name](errors)


class StepRunner:
    """Przebiegi wszystkich książek, najwyżej jeden na książkę. Jeden na proces UI, poza
    sesją przeglądarki, więc odświeżenie strony nie gubi trwającego kroku ani wyniku."""

    def __init__(self, command: Sequence[str] = COMMAND) -> None:
        self._command = command
        self._runs: dict[Path, StepRun] = {}
        self._lock = threading.Lock()

    def run_of(self, book: Path) -> StepRun | None:
        """Trwający albo ostatni przebieg kroku książki."""
        return self._runs.get(book)

    def start(self, book: Path, step: str, request: object) -> StepRun:
        """Uruchamia krok; gdy na książce już jakiś trwa (np. po kliknięciu w drugiej
        karcie), zwraca trwający."""
        job = encode_job(step, request)
        with self._lock:
            current = self._runs.get(book)
            if current is not None and current.running:
                return current
            process = subprocess.Popen(
                self._command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                encoding="utf-8",
                errors="replace",
            )
            assert process.stdin is not None
            with suppress(OSError), process.stdin as stdin:  # OSError: proces już nie żyje
                stdin.write(job)
            run = self._runs[book] = StepRun(book, step, process)
            return run

    def close(self, book: Path) -> None:
        """Zapomina zakończony przebieg."""
        with self._lock:
            run = self._runs.get(book)
            if run is not None and not run.running:
                del self._runs[book]
