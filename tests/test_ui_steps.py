"""FR-25, UI-3: proces kroku i jego obsługa. Bez Streamlita, więc działa bez dodatku `ui`."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
from pydantic import TypeAdapter

from kdp_studio.book_input import AplusBookInput, BookInput
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig
from kdp_studio.pipeline.book import LOCK_FILE, BookLock, lock_pid
from kdp_studio.services.aplus import AplusRequest, AplusResult
from kdp_studio.services.common import close_dead_session
from kdp_studio.services.errors import AppError, DataError
from kdp_studio.services.finalize import FinalizeRequest, FinalizeResult
from kdp_studio.services.images import ImagesRequest, ImagesResult
from kdp_studio.services.progress import Progress
from kdp_studio.services.state import book_state, recent_events
from kdp_studio.ui import step_process, step_runner
from kdp_studio.ui.labels import STEP_ERRORS, STEP_NAMES
from kdp_studio.ui.step_process import STEPS, EventWriter, Step, encode_job, run_job
from kdp_studio.ui.step_runner import Interrupted, Message, Part, StepRun, StepRunner
from tests.fake_step import replies, script, slow_step, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

PAGES = 24  # wystarczy na interior.pdf także w druku dwustronnym
TIMEOUT_S = 60


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


def _run_job(job: str) -> list[dict[str, Any]]:
    stream = io.StringIO()
    run_job(job, EventWriter(stream, threading.Lock()))
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def _run(command: Sequence[str], book: Path, request: FinalizeRequest | None = None) -> StepRun:
    """Krok do końca."""
    runner = StepRunner(command)
    run = runner.start(book, "finalize", request or FinalizeRequest(book=book))
    run.wait(TIMEOUT_S)
    assert not run.running
    return run


def test_every_step_and_error_has_a_label() -> None:
    assert set(STEP_NAMES) == set(STEPS)
    assert set(STEP_ERRORS) == set(AppError.__subclasses__())


def test_step_process_does_not_import_interfaces() -> None:
    """Krok startuje szybciej bez Streamlita, a D11 nie pozwala mu wołać CLI."""
    code = (
        f"import sys, {step_process.__name__}, {step_runner.__name__}; "
        "print(sorted({'streamlit', 'typer', 'kdp_studio.cli'} & set(sys.modules)))"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


# --- Proces kroku ----------------------------------------------------------------------------


def test_job_calls_the_service_and_reports_the_port(book: Path) -> None:
    (book / "page_02.png").unlink()
    events = _run_job(encode_job("finalize", FinalizeRequest(book=book)))

    assert events[0] == {"event": "started", "pid": os.getpid()}
    progress = [e for e in events if e["event"] == "progress"]
    assert [(e["done"], e["total"]) for e in progress] == [(0, 1), (1, 1)]
    assert any(e["event"] == "message" and "[1/1] page_02: ok" in e["text"] for e in events)
    assert [e["event"] for e in events[-2:]] == ["step_finished", "result"]
    assert events[-1]["data"]["pages_ok"] == PAGES


def test_job_keeps_the_whole_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    received: list[FinalizeRequest] = []

    def service(config: AppConfig, request: FinalizeRequest, progress: Progress) -> FinalizeResult:
        received.append(request)
        raise DataError(["błąd „testowy”"])

    monkeypatch.setitem(STEPS, "finalize", Step(FinalizeRequest, FinalizeResult, service))
    request = FinalizeRequest(
        book=tmp_path / "moja książka",
        values=BookInput(single_sided=False),
        names={"single_sided": "Druk"},
    )
    events = _run_job(encode_job("finalize", request))

    assert received == [request]
    error = {"event": "error", "type": "DataError", "errors": ["błąd „testowy”"]}
    assert events[1:] == [error]


@pytest.mark.parametrize(
    ("step", "request_", "result"),
    [
        (
            "images",
            ImagesRequest(
                book=Path("książka"),
                redo=["page_03"],
                values=BookInput(qa=True, image_quality="high"),
            ),
            ImagesResult("partial", ["page_03"], [], ["page_03"], 2, 0.1, ["x"], fatal=True),
        ),
        (
            "aplus",
            AplusRequest(
                book=Path("książka"),
                redo_features=[2],
                values=BookInput(aplus=AplusBookInput(color_page=True, qa=False)),
            ),
            AplusResult("ok", 7, True, "model", 0.2, provider_error="błąd"),
        ),
    ],
)
def test_paid_steps_cross_the_process_boundary(
    step: str, request_: object, result: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """UI-4: żądanie i wynik kroków `images` i `aplus` wracają z JSON bez zmian."""
    received: list[object] = []

    def service(config: AppConfig, request: object, progress: Progress) -> Any:
        received.append(request)
        return result

    original = STEPS[step]
    monkeypatch.setitem(STEPS, step, Step(original.request, original.result, service))
    events = _run_job(encode_job(step, request_))
    assert received == [request_]
    adapter = TypeAdapter(original.result)
    assert adapter.validate_python(events[-1]["data"]) == result
    assert not adapter.validate_python(events[-1]["data"]).complete


def test_bad_config_is_a_data_error(
    book: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(tmp_path / "nie ma"))
    events = _run_job(encode_job("finalize", FinalizeRequest(book=book)))
    assert events[-1]["type"] == "DataError"
    assert "brak pliku konfiguracji" in events[-1]["errors"][0]


def test_step_ends_when_the_ui_is_gone() -> None:
    class Closed(io.StringIO):
        def write(self, text: str) -> int:
            raise BrokenPipeError

    with pytest.raises(KeyboardInterrupt):
        EventWriter(Closed(), threading.Lock()).write("started")


# --- Obsługa procesu -------------------------------------------------------------------------


def test_finalize_in_a_real_process(book: Path) -> None:
    (book / "page_02.png").unlink()
    request = FinalizeRequest(book=book, values=BookInput(single_sided=False))
    run = _run(step_runner.COMMAND, book, request)

    assert isinstance(run.outcome, FinalizeResult) and run.outcome.complete
    assert run.outcome.interior is not None and not run.outcome.interior.single_sided
    assert run.part is not None and run.part.done == run.part.total >= 1
    assert any("Tryb druku: dwustronny" in message.text for message in run.messages)
    assert run.duration_s is not None and run.cost_usd is None
    state = book_state(book)
    assert not state.manifest.input.single_sided and not state.busy


def test_busy_book_is_refused_and_keeps_its_lock(book: Path) -> None:
    with BookLock(book):
        run = _run(step_runner.COMMAND, book)
        assert lock_pid(book) == os.getpid()
    assert type(run.outcome).__name__ == "BookBusyError"


@pytest.mark.parametrize("error", AppError.__subclasses__())
def test_service_errors_come_back_as_themselves(error: type[AppError], tmp_path: Path) -> None:
    command = replies({"event": "error", "type": error.__name__, "errors": ["raz", "dwa"]})
    outcome = _run(command, tmp_path).outcome
    assert type(outcome) is error and outcome.errors == ["raz", "dwa"]


def test_progress_and_lines_that_are_not_events(tmp_path: Path) -> None:
    run = _run(
        script(
            "print('tekst z biblioteki'); print('[1]'); print('{\"event\": \"nowe\"}')\n"
            'print(\'{"event": "message", "level": "warning", "text": "uwaga"}\')\n'
            'print(\'{"event": "progress", "label": "QA", "done": 1, "total": 3}\')\n'
            "print('{\"event\": \"resu', end='')"
        ),
        tmp_path,
    )
    assert run.messages == [Message("warning", "uwaga")]
    assert run.part == Part("QA", 1, 3)
    assert run.outcome == Interrupted(stopped=False, exit_code=0)


def test_crash_reports_the_exit_code(tmp_path: Path) -> None:
    run = _run(replies({"event": "started", "pid": 1}, exit_code=7), tmp_path)
    assert run.outcome == Interrupted(stopped=False, exit_code=7)


@pytest.mark.parametrize(
    "event",
    [
        {"event": "result", "data": {"status": "nieznany"}},
        {"event": "error", "type": "NieznanyError", "errors": []},
    ],
)
@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_bad_reply_still_ends_the_run(event: dict[str, Any], tmp_path: Path) -> None:
    assert isinstance(_run(replies(event), tmp_path).outcome, Interrupted)


@pytest.mark.parametrize("stubborn", [False, True])
def test_stop_ends_the_process_and_frees_the_book(
    stubborn: bool, book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(step_runner, "STOP_GRACE_S", 0.3)
    runner = StepRunner(slow_step(stubborn=stubborn))
    request = FinalizeRequest(book=book)
    run = runner.start(book, "finalize", request)
    until(lambda: run.messages != [])
    assert run.part == Part("Obróbka", 1, 4)
    assert book_state(book).busy
    assert runner.start(book, "finalize", request) is run  # drugie kliknięcie
    runner.close(book)  # trwającego kroku nie da się zamknąć
    assert runner.run_of(book) is run

    run.stop()
    run.stop()
    run.wait(TIMEOUT_S)

    assert isinstance(run.outcome, Interrupted) and run.outcome.stopped
    assert not book_state(book).busy
    killed = [e.event for e in recent_events(book, 5) if e.event == "step_killed"]
    # Windows nie ma łagodnego przerwania, więc tam każde „Stop” to zabicie procesu.
    assert killed == (["step_killed"] if stubborn or sys.platform == "win32" else [])
    run.stop()  # po końcu nic nie robi
    runner.close(book)
    assert runner.run_of(book) is None


def test_book_can_be_finished_after_stop(book: Path) -> None:
    run = StepRunner(slow_step()).start(book, "finalize", FinalizeRequest(book=book))
    until(lambda: run.messages != [])
    run.stop()
    run.wait(TIMEOUT_S)
    assert main(["finalize", str(book)]) == ExitCode.OK


# --- Blokada po zabitym procesie -------------------------------------------------------------


def test_only_the_lock_of_the_dead_process_is_removed(book: Path) -> None:
    assert lock_pid(book) is None and not close_dead_session(book, os.getpid())
    with BookLock(book):
        assert lock_pid(book) == os.getpid()
        assert not close_dead_session(book, os.getpid() + 1)
        assert (book / LOCK_FILE).exists()
        assert close_dead_session(book, os.getpid())
        assert not (book / LOCK_FILE).exists()
    event = recent_events(book, 1)[0]
    assert (event.event, event.fields["pid"]) == ("step_killed", os.getpid())


def test_unreadable_lock_stays(book: Path) -> None:
    (book / LOCK_FILE).write_bytes(b"\xff\xfe")
    assert lock_pid(book) is None
    assert not close_dead_session(book, os.getpid())
    assert (book / LOCK_FILE).exists()
