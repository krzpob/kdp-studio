"""Teksty wspólne dla stron UI: nazwy stanów, plakietki, daty (bez Streamlita)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime

from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.plan import CALL_LABELS, PlannedCall
from kdp_studio.services.errors import (
    AppError,
    BookBusyError,
    BudgetExceededError,
    DataError,
    ProviderFailedError,
)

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
PUBLISHED: Label = ("violet", "w sprzedaży")  # FR-28: książka z wpisem `published`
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

# Kroki uruchamiane z UI i słowa, którymi UI mówi to, co CLI kodami wyjścia (§9.3).
STEP_NAMES = {
    "new-book": "Pomysły nowej książki",
    "ideas": "Nowe pomysły",
    "images": "Grafiki stron",
    "front-matter": "Strony wstępne",
    "belongs-to": "Strona „This book belongs to…”",
    "belongs-to-remove": "Usunięcie strony „This book belongs to…”",
    "finalize": "Składanie książki",
    "cover": "Okładka",
    "aplus": "A+ Content",
    "market-copy": "Kopia na inny rynek",
    "pages": "Nowe strony",
}
STEP_DONE: Label = ("green", "gotowe")
STEP_PARTIAL: Label = ("orange", "częściowo")
STEP_STOPPED: Label = ("gray", "zatrzymane")
STEP_CRASHED: Label = ("red", "awaria")
STEP_ERRORS: dict[type[AppError], Label] = {
    DataError: ("red", "błąd danych"),
    BookBusyError: ("orange", "książka zajęta"),
    BudgetExceededError: ("red", "przekroczony limit kosztu"),
    ProviderFailedError: ("red", "błąd dostawcy"),
}


def printing(single_sided: bool) -> str:
    return "jednostronny" if single_sided else "dwustronny"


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


def calls_text(calls: Sequence[PlannedCall]) -> str:
    """Wywołania pozycji planu (#90), np. „grafiki 1 (do 3), QA 1 (do 3)”."""
    parts = []
    for call in calls:
        text = f"{CALL_LABELS[call.kind]} {call.count}"
        if call.max_count != call.count:
            text += f" (do {call.max_count})"
        parts.append(text)
    return ", ".join(parts) or "bez wywołań API"


def cost_range(cost: float, top: float) -> str:
    return format_usd(cost) if top == cost else f"{format_usd(cost)} (do {format_usd(top)})"
