"""Prawdziwe `kdp-studio ui` w osobnym procesie dla scenariuszy `@ui` (NFR-14)."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from kdp_studio.config import CMYK_PROFILE_ENV

START_TIMEOUT_S = 60
STOP_TIMEOUT_S = 10
COMMAND = (sys.executable, "-c", "from kdp_studio.cli import run; run()", "ui")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port: int = probe.getsockname()[1]
    return port


def _environment(port: int) -> dict[str, str]:
    """Port i tryb bez otwierania przeglądarki; resztę opcji Streamlita ustawia `run_ui()`.

    `kdp-studio ui` wczytuje `.env`, ale ustawionych zmiennych nie nadpisuje, nawet pustych.
    Dzięki temu test nie dostanie prawdziwego klucza ani profilu ICC użytkownika.
    """
    return os.environ | {
        "STREAMLIT_SERVER_PORT": str(port),
        "STREAMLIT_SERVER_HEADLESS": "true",
        "OPENAI_API_KEY": "",
        CMYK_PROFILE_ENV: "",
        "PYTHONUNBUFFERED": "1",
    }


def _ready(url: str) -> bool:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # bez proxy z systemu
    try:
        with opener.open(f"{url}/_stcore/health", timeout=1) as response:
            return bool(response.status == 200)
    except (urllib.error.URLError, OSError):
        return False


def _stop(process: subprocess.Popen[bytes]) -> None:
    """Kończy UI razem z jego procesami: Streamlitem i trwającym krokiem."""
    if sys.platform == "win32":
        kill = ["taskkill", "/F", "/T", "/PID", str(process.pid)]
        subprocess.run(kill, capture_output=True, check=False)
        process.wait(STOP_TIMEOUT_S)
        return
    for kill_signal in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_TIMEOUT_S
        if not _signal_group(process, kill_signal):
            break
        while _signal_group(process, 0) and time.monotonic() < deadline:
            time.sleep(0.05)
    process.wait(STOP_TIMEOUT_S)


def _signal_group(process: subprocess.Popen[bytes], number: int) -> bool:
    """Sygnał do całej grupy (0: samo sprawdzenie); False, gdy nikt w niej już nie działa."""
    if sys.platform == "win32":
        return False
    process.poll()  # odbiera zakończony proces, który inaczej zostałby w grupie
    try:
        os.killpg(process.pid, number)
    except (ProcessLookupError, PermissionError):  # EPERM: macOS, gdy procesy już się kończą
        return False
    return True


@contextmanager
def running_ui(log: Path) -> Iterator[str]:
    """Uruchamia UI w katalogu roboczym testu, czeka na start i podaje adres."""
    port = _free_port()
    url = f"http://127.0.0.1:{port}"
    with log.open("wb") as output:
        process = subprocess.Popen(
            COMMAND,
            env=_environment(port),
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # własna grupa procesów dla `_stop()`
        )
        try:
            deadline = time.monotonic() + START_TIMEOUT_S
            while not _ready(url):
                if process.poll() is not None or time.monotonic() > deadline:
                    text = log.read_text(encoding="utf-8", errors="replace")
                    raise RuntimeError(f"UI nie ruszyło (kod {process.returncode}):\n{text}")
                time.sleep(0.1)
            yield url
        finally:
            _stop(process)
