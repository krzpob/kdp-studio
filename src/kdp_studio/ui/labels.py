"""Teksty wspólne dla stron UI: nazwy stanów, plakietki, daty (bez Streamlita)."""

from __future__ import annotations

import re
from datetime import datetime

# Kolor plakietki Streamlita i nazwa stanu. Testy sprawdzają, że każdy stan z manifestu ma nazwę.
Label = tuple[str, str]

BOOK_STATUS: dict[str, Label] = {
    "ideas_ready": ("blue", "pomysły gotowe"),
    "raw_ready": ("blue", "grafiki gotowe"),
    "completed": ("green", "ukończona"),
    "partial": ("orange", "niekompletna"),
    "failed": ("red", "błąd"),
    "budget_exceeded": ("red", "przekroczony limit kosztu"),
    "running": ("gray", "w trakcie"),  # tylko manifesty sprzed FR-17
}
PAGE_STATUS: dict[str, Label] = {
    "pending": ("gray", "brak grafiki"),
    "raw_ok": ("blue", "przed obróbką"),
    "ok": ("green", "gotowa"),
    "failed": ("red", "błąd"),
}
NOT_MADE: Label = ("gray", "brak")
COVER_STATUS: dict[str, Label] = {
    "ok": ("green", "gotowa"),
    "qa_failed": ("orange", "gotowa, ale QA jej nie zaliczyło"),
    "failed": ("red", "błąd"),
}
APLUS_STATUS: dict[str, Label] = {
    "ok": ("green", "gotowe"),
    "partial": ("orange", "niekompletne"),
    "failed": ("red", "błąd"),
}


def plain(text: str) -> str:
    """Tekst bez znaczenia w Markdownie: tytuły i błędy mogą mieć `$`, `*`, `_` albo `:`."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text)


def badge(label: Label) -> str:
    color, text = label
    return f":{color}-badge[{plain(text)}]"


def local_time(time: str, pattern: str = "%d.%m.%Y %H:%M:%S") -> str:
    """Czas ISO 8601 z plików książki (UTC) w strefie komputera; inny tekst bez zmian."""
    try:
        return datetime.fromisoformat(time).astimezone().strftime(pattern)
    except ValueError:
        return time
