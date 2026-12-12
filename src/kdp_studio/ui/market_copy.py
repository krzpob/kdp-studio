"""Kopia książki na inny rynek w UI (FR-29): przycisk w nagłówku książki, wybór rynku o innym
języku, plan z kosztem i potwierdzenie.

Krok działa na katalogu kopii, nie oryginału, więc pod nim jest zapisany jego przebieg. Do
końca kroku strona oryginału pokazuje sam postęp, a po nim otwiera kopię.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import streamlit as st

from kdp_studio.config import AppConfig
from kdp_studio.services.errors import AppError
from kdp_studio.services.market_copy import (
    MarketCopyRequest,
    MarketCopyResult,
    copy_markets,
    market_copy_plan,
)
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import plain
from kdp_studio.ui.redo import NoteProgress, RedoKind, plan_box
from kdp_studio.ui.step_panel import step_panel, step_runner

COPY = RedoKind(
    "market_copy",
    "market-copy",
    "market_copy",
    ("kopię", "kopie", "kopii"),
    "Kopia na inny rynek",
    "z ponowieniem",
)
OPEN_KEY = COPY.key("open")
MARKET_KEY = COPY.key("market")
_SHOWN = COPY.key("shown")  # książka, pod której nagłówkiem ramka jest rozwinięta
_TARGETS = COPY.key("targets")  # oryginał → katalog kopii, którą uruchomiła ta sesja


def copy_button(state: BookState, busy: bool) -> None:
    """Przycisk w nagłówku książki; ramka pod nagłówkiem otwiera się i zamyka."""
    ready = len(state.manifest.ok_pages) == len(state.manifest.pages)
    st.button(
        "Kopia na inny rynek",
        key=OPEN_KEY,
        icon=":material/translate:",
        disabled=busy or not ready,
        on_click=_toggle,
        args=(str(state.path),),
        help="Nowa książka z tymi samymi stronami i grafikami, z tekstami w innym języku (FR-29)."
        if ready
        else "Najpierw dokończ książkę: wszystkie strony muszą być gotowe.",
    )


def _toggle(book: str) -> None:
    if st.session_state.get(_SHOWN) == book:
        del st.session_state[_SHOWN]
    else:
        st.session_state[_SHOWN] = book


def copy_box(state: BookState, busy: bool) -> None:
    """Rynek, plan i „Potwierdź” (zasada 4 z docs/ui.md)."""
    if st.session_state.get(_SHOWN) != str(state.path):
        return

    def options(config: AppConfig) -> tuple[Any, ...]:
        markets = config.markets.markets
        allowed = copy_markets(config, state.manifest)
        if st.session_state.get(MARKET_KEY) not in allowed:  # inna książka, inny język
            st.session_state[MARKET_KEY] = None
        st.selectbox(
            "Rynek kopii",
            allowed,
            key=MARKET_KEY,
            placeholder="Wybierz rynek",
            format_func=lambda key: f"{key} ({markets[key].domain})",
            disabled=busy,
            help="Tylko rynki o innym języku, których znaki ma czcionka programu. Na rynkach "
            "z tym samym językiem KDP sprzedaje tę książkę, a druga byłaby duplikatem.",
        )
        return (st.session_state[MARKET_KEY],)

    def started(target: Path) -> None:
        st.session_state.setdefault(_TARGETS, {})[str(state.path)] = str(target)
        st.session_state.pop(_SHOWN, None)

    plan_box(
        COPY,
        state,
        f"**{COPY.title}**",
        (),
        busy,
        options=options,
        request=lambda values: MarketCopyRequest(book=state.path, market=str(values[0])),
        plan=lambda config, request: market_copy_plan(config, request, NoteProgress()),
        help_text="Tytuł, podtytuł i słowa kluczowe model napisze od nowa dla kupujących na tym "
        "rynku, a opis i teksty A+ przetłumaczy. Strony i grafiki zostają te same.",
        confirm="zrób kopię",
        allowed=lambda values: values[0] is not None,
        run_on=lambda plan: Path(plan.book),
        on_target=started,
    )


def copy_progress(book: Path, book_param: str) -> bool:
    """Trwająca albo nieudana kopia tej książki w miejscu jej strony; True: strona narysowana.
    Gotowa kopia zmienia adres na swój."""
    targets: dict[str, str] = st.session_state.get(_TARGETS, {})
    target = targets.get(str(book))
    run = None if target is None else step_runner().run_of(Path(target))
    if target is None or run is None:  # zamknięty wynik
        targets.pop(str(book), None)
        return False
    running = run.running
    if not running and isinstance(run.outcome, MarketCopyResult):
        # Wynik zostaje w przebiegu: pokaże go strona kopii.
        targets.pop(str(book), None)
        st.query_params[book_param] = Path(target).name
        st.rerun()
    st.title("Kopia na inny rynek")
    st.caption(plain(f"Oryginał: {book.name} · katalog kopii: {target}"))
    if isinstance(run.outcome, AppError):
        st.caption("Zamknij wynik, aby wrócić do oryginału.")
    step_panel(run, running)
    return True


def source_caption(state: BookState) -> None:
    """Pod nagłówkiem kopii: z czego powstała."""
    source = state.manifest.source
    if source is not None:
        st.caption(plain(f"Kopia książki {Path(source.book).name} z rynku {source.market}"))
