"""Pole „Limit kosztu” książki (FR-10, FR-25, #128): limit należy do książki i każdy krok
bierze go z manifestu. Zapis to krótka usługa `set_book_limit()` w procesie strony (jak zapis
pomysłów, UI-5), pod blokadą książki, więc nie działa w trakcie kroku.

Pole jest w nagłówku strony książki i pod komunikatem o wyczerpanym limicie w ramce planu.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import streamlit as st

from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.providers import book_limit, set_book_limit
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import plain

LIMIT_KEY = "book_limit"  # klucze widżetów (NFR-14): `<key>_value`, `<key>_save`, `<key>_result`
LIMIT_LABEL = "Limit kosztu"


class Notes:
    """Port `Progress` krótkiego zapisu w procesie strony: komunikaty usługi trafiają pod
    przycisk (limit kosztu, publikacja FR-28)."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def step_started(self, step: str) -> None:
        pass

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        pass

    @contextmanager
    def track(self, label: str, total: int) -> Iterator[Callable[[], None]]:
        yield lambda: None

    def info(self, message: str) -> None:
        self.lines.append(message)

    def warning(self, message: str) -> None:
        self.lines.append(message)


@dataclass(frozen=True)
class _Saved:
    book: str
    errors: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)


def current_limit(state: BookState) -> float | None:
    """Limit, który obowiązuje następne kroki książki (bez własnych limitów sekcji); przy
    złej konfiguracji tylko ten z manifestu (None: nie wiadomo, błąd pokazują karty)."""
    try:
        config = read_config()
    except AppError:
        return state.manifest.input.max_cost
    return book_limit(config, state.manifest)


def limit_editor(state: BookState, busy: bool, key: str = LIMIT_KEY) -> None:
    """Pole z limitem książki i przycisk „Zapisz limit”; wynik pod przyciskiem."""
    current = current_limit(state)
    if current is None:
        st.caption("Limitu nie da się teraz zmienić: popraw konfigurację programu.")
        return
    value_key, marker = f"{key}_value", f"{key}_for"
    # Nowa książka albo limit zmieniony gdzie indziej (CLI, druga karta): pole od nowa.
    if st.session_state.get(marker) != (str(state.path), current):
        st.session_state[marker] = (str(state.path), current)
        st.session_state[value_key] = current
    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.number_input(
            f"{LIMIT_LABEL} książki (USD)",
            min_value=0.01,
            step=0.5,
            format="%.2f",
            key=value_key,
            disabled=busy,
            help="Wszystkie kroki tej książki razem (FR-10). Nowy limit obowiązuje każdy "
            "następny krok, w UI i w CLI.",
        )
        st.button(
            "Zapisz limit",
            key=f"{key}_save",
            icon=":material/save:",
            disabled=busy,
            on_click=_save,
            args=(state, value_key, key),
        )
    if busy:
        st.caption("Książka jest zajęta: limit zmienisz po końcu trwającego kroku.")
    _show_result(state, key)


def _save(state: BookState, value_key: str, key: str) -> None:
    notes = Notes()
    value = st.session_state.get(value_key)
    try:
        changed = set_book_limit(read_config(), state.path, float(value or 0), notes)
    except AppError as e:
        st.session_state[f"{key}_result"] = _Saved(str(state.path), errors=e.errors)
        return
    infos = notes.lines if changed else ["Limit bez zmian."]
    st.session_state[f"{key}_result"] = _Saved(str(state.path), infos=infos)


def _show_result(state: BookState, key: str) -> None:
    result = st.session_state.get(f"{key}_result")
    if not isinstance(result, _Saved) or result.book != str(state.path):
        return
    with st.container(key=f"{key}_result"):
        if result.errors:
            st.error("\n".join(f"- {plain(line)}" for line in result.errors), title="Nie zapisano")
        else:
            st.success("\n".join(plain(line) for line in result.infos))
