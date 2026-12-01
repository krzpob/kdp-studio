"""NFR-14: uruchamianie UI dla scenariuszy `@ui`. Te testy nie potrzebują Streamlita ani Chrome."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from dotenv import load_dotenv

from kdp_studio.config import CMYK_PROFILE_ENV
from tests.scenariusze import ui_server
from tests.scenariusze.ui_server import running_ui

# Odpowiada na sprawdzenie startu jak Streamlit i ma proces potomny, jak UI z krokiem.
SERVER = """
import http.server, os, socketserver, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
print("potomek", child.pid, flush=True)
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
address = ("127.0.0.1", int(os.environ["STREAMLIT_SERVER_PORT"]))
socketserver.TCPServer(address, Handler).serve_forever()  # HTTPServer pyta DNS o nazwę hosta
"""


def test_env_file_cannot_add_real_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """UI wczytuje `.env` użytkownika, a tam jest prawdziwy klucz."""
    for name, value in ui_server._environment(8501).items():
        monkeypatch.setenv(name, value)
    env_file = tmp_path / ".env"
    lines = [f"{name}=prawdziwe" for name in ("OPENAI_API_KEY", CMYK_PROFILE_ENV)]
    env_file.write_text("\n".join(lines), encoding="utf-8")
    load_dotenv(env_file)  # tak samo jak w `cli.run()`
    assert (os.environ["OPENAI_API_KEY"], os.environ[CMYK_PROFILE_ENV]) == ("", "")


def test_failed_start_shows_the_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    command = (sys.executable, "-c", "print('brak dodatku ui'); raise SystemExit(1)")
    monkeypatch.setattr(ui_server, "COMMAND", command)
    log = tmp_path / "ui.log"
    with pytest.raises(RuntimeError, match="kod 1") as error, running_ui(log):
        pass
    assert "brak dodatku ui" in str(error.value)
    assert "brak dodatku ui" in log.read_text(encoding="utf-8")


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        command = ["tasklist", "/FI", f"PID eq {pid}", "/NH"]
        output = subprocess.run(command, capture_output=True, text=True, check=True).stdout
        return str(pid) in output
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


def test_stop_ends_child_processes_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ui_server, "COMMAND", (sys.executable, "-c", SERVER))
    log = tmp_path / "ui.log"
    with running_ui(log):
        child = int(log.read_text(encoding="utf-8").split()[1])
        assert _alive(child)
    deadline = time.monotonic() + 10
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert not _alive(child)
