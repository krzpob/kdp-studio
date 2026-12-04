"""Strony wstępne z wariantami (FR-25, UI-7; FR-23, FR-14).

Ramka `front-matter`: strona 1 (tytułowa albo „This book belongs to…”), instrukcja, wariant
strony praw autorskich i właściciel praw, „nowe grafiki także aktualnych stron” (`--redo`),
QA i jakość, potem plan z kosztem i „Potwierdź”. Książki sprzed FR-23 (bez właściciela praw)
mają też osobną stronę FR-14 (`belongs-to`) z przyciskiem usuwania. Wartości startowe są
z manifestu, a bez nich z settings.yaml, jak w poleceniu `front-matter`.
"""

from __future__ import annotations

from typing import Any, get_args

import streamlit as st

from kdp_studio.book_input import BookInput, SectionInput
from kdp_studio.config import AppConfig, CopyrightVariant, FirstPage
from kdp_studio.services.front_matter import (
    BelongsToRequest,
    FrontMatterRequest,
    belongs_to_plan,
    front_matter_plan,
)
from kdp_studio.services.state import BookState
from kdp_studio.ui.redo import RedoKind, image_options, plan_box
from kdp_studio.ui.step_panel import step_runner

NOUN = ("stronę", "strony", "stron")
FRONT = RedoKind(
    "front_matter",
    "front-matter",
    "front_matter",
    NOUN,
    "Strony wstępne",
    "z ponowieniami",
    free="Bez nowych grafik: program złoży strony wstępne z obecnych grafik, bez kosztu.",
)
BELONGS = RedoKind(
    "belongs_to",
    "belongs-to",
    "belongs_to",
    NOUN,
    "Strona „This book belongs to…” (FR-14)",
    "z ponowieniami",
    free="Ramka jest aktualna: program wpisze tylko napis, bez kosztu.",
)
REMOVE_KEY = "belongs_to_remove"
FIRST_PAGES: dict[FirstPage, str] = {
    "title": "Strona tytułowa",
    "belongs-to": "„This book belongs to…”",
}
COPYRIGHTS: dict[CopyrightVariant, str] = {
    "minimal": "minimalna",
    "short": "krótka",
    "full": "pełna",
}
assert set(FIRST_PAGES) == set(get_args(FirstPage))
assert set(COPYRIGHTS) == set(get_args(CopyrightVariant))


def front_boxes(state: BookState, busy: bool) -> None:
    """Nad galerią stron wstępnych: ramka `front-matter` i, w starszych książkach, FR-14."""
    _front_matter(state, busy)
    if state.manifest.input.copyright_owner is None:
        _belongs_to(state, busy)


def _front_options(config: AppConfig, state: BookState, busy: bool) -> tuple[Any, ...]:
    inp = state.manifest.input
    settings = config.settings
    section = inp.front_matter or SectionInput()
    defaults = {
        "first_page": inp.first_page or settings.front_matter.first_page,
        "instructions": (
            settings.front_matter.instructions if inp.instructions is None else inp.instructions
        ),
        "copyright": inp.copyright or settings.front_matter.copyright,
        "owner": inp.copyright_owner or settings.publisher.copyright_owner or "",
        "redo": False,
    }
    for name, value in defaults.items():
        st.session_state.setdefault(FRONT.key(name), value)
    qa, quality = image_options(FRONT, config, section.qa, section.image_quality, busy)
    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.radio(
            "Strona 1",
            list(FIRST_PAGES),
            key=FRONT.key("first_page"),
            format_func=FIRST_PAGES.__getitem__,
            horizontal=True,
            disabled=busy,
        )
        st.segmented_control(
            "Strona praw autorskich",
            list(COPYRIGHTS),
            key=FRONT.key("copyright"),
            format_func=COPYRIGHTS.__getitem__,
            required=True,
            disabled=busy,
        )
    st.text_input("Właściciel praw autorskich", key=FRONT.key("owner"), disabled=busy)
    with st.container(horizontal=True):
        st.toggle("Instrukcja kolorowania", key=FRONT.key("instructions"), disabled=busy)
        st.toggle(
            "Nowe grafiki także aktualnych stron",
            key=FRONT.key("redo"),
            help="Jak front-matter --redo: model rysuje grafiki stron wstępnych od nowa.",
            disabled=busy,
        )
    state_of = st.session_state
    return (
        qa,
        quality,
        str(state_of[FRONT.key("first_page")]),
        bool(state_of[FRONT.key("instructions")]),
        str(state_of[FRONT.key("copyright")]),
        str(state_of[FRONT.key("owner")]).strip(),
        bool(state_of[FRONT.key("redo")]),
    )


def _front_request(state: BookState, values: tuple[Any, ...]) -> FrontMatterRequest:
    qa, quality, first_page, instructions, variant, owner, redo = values
    section = state.manifest.input.front_matter or SectionInput()
    inp = BookInput.model_validate(
        {
            "first_page": first_page,
            "instructions": instructions,
            "copyright": variant,
            "copyright_owner": owner or None,
            "front_matter": {"qa": qa, "image_quality": quality, "max_cost": section.max_cost},
        }
    )
    return FrontMatterRequest(book=state.path, values=inp, redo=redo)


def _front_matter(state: BookState, busy: bool) -> None:
    plan_box(
        FRONT,
        state,
        "**Strony wstępne z wariantami**",
        (),
        busy,
        options=lambda config: _front_options(config, state, busy),
        request=lambda values: _front_request(state, values),
        plan=lambda config, req: front_matter_plan(config, req),
        help_text="Strona 1, prawa autorskie i instrukcja. Napisy wpisuje program, model rysuje "
        "tylko grafikę. Zmiana wariantu zmienia liczbę stron książki, więc potem złóż ją "
        "jeszcze raz.",
        confirm="zrób strony wstępne",
    )


def _belongs_request(state: BookState, values: tuple[Any, ...]) -> BelongsToRequest:
    qa, quality = values
    given = state.manifest.input.belongs_to or SectionInput()
    section = SectionInput.model_validate(
        {"qa": qa, "image_quality": quality, "max_cost": given.max_cost}
    )
    return BelongsToRequest(book=state.path, values=BookInput(belongs_to=section))


def _belongs_to(state: BookState, busy: bool) -> None:
    section = state.manifest.input.belongs_to or SectionInput()
    plan_box(
        BELONGS,
        state,
        f"**{BELONGS.title}**",
        (),
        busy,
        options=lambda config: image_options(
            BELONGS, config, section.qa, section.image_quality, busy
        ),
        request=lambda values: _belongs_request(state, values),
        plan=lambda config, req: belongs_to_plan(config, req),
        help_text="Ramka w motywie książki od modelu, napis i miejsce na imię wpisuje program. "
        "Książka bez strony praw autorskich (sprzed FR-23) ma ją jako osobną stronę.",
        confirm="zrób stronę",
    )
    if state.manifest.front_matter.belongs_to is not None:

        def remove() -> None:
            step_runner().start(state.path, "belongs-to-remove", BelongsToRequest(book=state.path))

        st.button(
            "Usuń stronę „This book belongs to…”",
            key=REMOVE_KEY,
            icon=":material/delete:",
            on_click=remove,
            disabled=busy,
            help="Strona znika z książki i z canva.md; surowa grafika zostaje w raw/.",
        )
