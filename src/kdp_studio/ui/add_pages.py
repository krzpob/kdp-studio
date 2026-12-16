"""Dodaj strony (FR-25, UI-11, FR-32): nowe strony na końcu gotowej książki.

Ramka nad galerią: liczba nowych stron albo, dla książki z własnymi scenami (FR-26), tabela
nowych scen jak w formularzu nowej książki (UI-10). Plan liczy `add_pages_plan()` w procesie
strony, bez wywołań API; krok `pages` startuje dopiero po „Potwierdź”, a grafiki nowych stron
robi potem zwykły krok grafik z kreatora.
"""

from __future__ import annotations

import json
from typing import Any

import streamlit as st

from kdp_studio.book_input import BookInputError, parse_scenes
from kdp_studio.characters import cast_ids
from kdp_studio.config import AppConfig
from kdp_studio.services.errors import DataError
from kdp_studio.services.pages import AddPagesRequest, add_pages_plan, max_new_pages
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import plain
from kdp_studio.ui.redo import RedoKind, plan_box
from kdp_studio.ui.story_form import SceneKeys, clear_scenes, scene_input, scene_rows, scenes_table
from kdp_studio.validation import plural

ADD_PAGES = RedoKind(
    "add_pages",
    "pages",
    "add_pages_item",
    ("stronę", "strony", "stron"),
    title="Dodaj strony",
    retries="z dogenerowaniem odrzuconych pomysłów",
    free="Pomysły nowych stron są w zapasie: dopisanie stron nic nie kosztuje. Grafiki zrobi "
    "potem krok grafik.",
)
FRAME_KEY = "add_pages_frame"  # kontener z rozwijaną ramką (NFR-14)
COUNT_KEY = "add_pages_count"
SCENES = SceneKeys(
    table="add_pages_scenes",
    upload="add_pages_upload",
    data="add_pages_scenes_data",
    notes="add_pages_scenes_notes",
)


def add_pages_box(state: BookState, busy: bool) -> None:
    """Zwinięta ramka „Dodaj strony” nad galerią; bez niej dla książki opublikowanej (FR-28)
    i w trakcie kroku."""
    manifest = state.manifest
    if manifest.published is not None or busy:
        return
    own = bool(manifest.input.scenes)
    with st.container(key=FRAME_KEY), st.expander("Dodaj strony", icon=":material/add:"):
        heading = "**Dodaj strony** " + plain(
            f"na końcu książki ({plural(len(manifest.pages), 'grafika', 'grafiki', 'grafik')})"
        )
        if own:
            help_text = (
                "Książka ma Twoje sceny (FR-26), więc nowe strony powstają tylko z nowych scen: "
                "model je przetłumaczy, a zapas uzupełni."
            )
        else:
            help_text = (
                "Pomysły najpierw z zapasu (bez kosztu), brakujące wymyśli model. Grafiki "
                "nowych stron zrobi potem krok grafik; plan mówi, co jeszcze się zmieni "
                "(margines, okładka, cena)."
            )
        plan_box(
            ADD_PAGES,
            state,
            heading,
            (),
            busy,
            options=lambda config: _scenes(state) if own else _count(config, state),
            request=lambda values: _request(state, own, values),
            plan=add_pages_plan,
            help_text=help_text,
            on_start=lambda: _reset(own),
            confirm="dodaj strony",
            allowed=lambda values: own or bool(values[0]),
        )


def _count(config: AppConfig, state: BookState) -> tuple[Any, ...]:
    """Pole liczby nowych stron, od 1 do granicy z limitów FR-32."""
    top = max_new_pages(config, state.manifest)
    if top < 1:
        st.caption(
            "Ta książka nie zmieści więcej stron (limit grafik, stron formatu albo przejście "
            "przez 100 grafik)."
        )
        return (0,)
    st.session_state.setdefault(COUNT_KEY, 1)
    if st.session_state[COUNT_KEY] > top:
        st.session_state[COUNT_KEY] = top
    st.number_input("Nowe strony", min_value=1, max_value=top, step=1, key=COUNT_KEY)
    return (int(st.session_state[COUNT_KEY]),)


def _scenes(state: BookState) -> tuple[Any, ...]:
    """Tabela nowych scen jak w UI-10; wartość to jej wiersze (zmiana chowa plan)."""
    scenes_table(SCENES, cast_ids(state.manifest.input.characters or []), [])
    return (json.dumps(scene_input(scene_rows(SCENES)), ensure_ascii=False, sort_keys=True),)


def _request(state: BookState, own: bool, values: tuple[Any, ...]) -> AddPagesRequest:
    if not own:
        return AddPagesRequest(book=state.path, add=int(values[0]))
    try:
        scenes = parse_scenes(json.loads(values[0]), "--add-scenes")
    except BookInputError as e:
        raise DataError(e.errors) from e
    return AddPagesRequest(book=state.path, scenes=scenes)


def _reset(own: bool) -> None:
    if own:
        clear_scenes(SCENES)
    else:
        st.session_state.pop(COUNT_KEY, None)
