"""Uruchomienie UI (FR-25): osobny proces Streamlita i argumenty skryptu `app.py`.

Bez importu Streamlita, bo tego modułu używa też CLI bez dodatku `ui`.
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

APP = Path(__file__).with_name("app.py")

# Flagi mają pierwszeństwo przed config.toml i zmiennymi Streamlita. Bez adresu Streamlit
# nasłuchuje na wszystkich interfejsach, a UI będzie mógł wydawać pieniądze z klucza API.
STREAMLIT_OPTIONS = {
    "server.address": "127.0.0.1",
    "browser.gatherUsageStats": "false",
    "server.showEmailPrompt": "false",  # bez pytania o e-mail przy pierwszym uruchomieniu
    "client.toolbarMode": "viewer",  # bez przycisku „Deploy”
}


@dataclass(frozen=True)
class UiArgs:
    output_dir: Path  # katalog z książkami; strona pokazuje tylko książki z niego
    book: str | None = None  # nazwa katalogu książki otwartej na początku zamiast listy

    def to_argv(self) -> list[str]:
        return [str(self.output_dir), *([] if self.book is None else [self.book])]

    @classmethod
    def from_argv(cls, argv: Sequence[str]) -> UiArgs:
        output_dir, *rest = argv
        return cls(Path(output_dir), rest[0] if rest else None)


def streamlit_command(args: UiArgs) -> list[str]:
    options = [f"--{name}={value}" for name, value in STREAMLIT_OPTIONS.items()]
    streamlit = [sys.executable, "-m", "streamlit", "run", str(APP)]
    return [*streamlit, *options, "--", *args.to_argv()]


def run_ui(args: UiArgs) -> int:
    """Działa do Ctrl+C; zwraca kod wyjścia Streamlita."""
    try:
        return subprocess.run(streamlit_command(args), check=False).returncode
    except KeyboardInterrupt:  # zwykły sposób zamknięcia UI
        return 0
