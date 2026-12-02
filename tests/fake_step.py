"""Fałszywe procesy kroku (FR-25) dla testów `step_runner` i stron UI."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Prawdziwy proces kroku z podmienioną usługą: trzyma blokadę książki i czeka na przerwanie.
_SLOW = """
import sys, time
from kdp_studio.services.common import book_session
from kdp_studio.ui import step_process as sp

def slow(config, request, progress):
    with book_session(request.book, "info"), progress.track("Obróbka", 4) as advance:
        advance()
        progress.info("czekam")
        while True:
            try:
                time.sleep(60)
            except KeyboardInterrupt:
                {on_interrupt}

sp.STEPS["finalize"] = sp.Step(sp.FinalizeRequest, sp.FinalizeResult, slow)
sys.exit(sp.main())
"""


def script(code: str) -> list[str]:
    return [sys.executable, "-c", code]


def replies(*events: dict[str, Any], exit_code: int = 0) -> list[str]:
    """Proces, który wypisuje gotowe zdarzenia i kończy się podanym kodem."""
    return script(
        "import json, sys; sys.stdin.read()\n"
        f"for event in {list(events)!r}: print(json.dumps(event))\n"
        f"sys.exit({exit_code})"
    )


def records(job: Path, *events: dict[str, Any]) -> list[str]:
    """Jak `replies()`, ale najpierw zapisuje stdin (krok i żądanie) do pliku `job`."""
    return script(
        "import json, pathlib, sys\n"
        f"pathlib.Path({str(job)!r}).write_text(sys.stdin.read(), encoding='utf-8')\n"
        f"for event in {list(events)!r}: print(json.dumps(event))\n"
    )


def slow_step(*, stubborn: bool = False) -> list[str]:
    """Krok, który trwa do „Stop”; `stubborn` ignoruje prośbę i trzeba go zabić."""
    return script(_SLOW.format(on_interrupt="pass" if stubborn else "raise"))


def until(condition: Callable[[], bool], timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "warunek nie spełnił się na czas"
        time.sleep(0.02)
