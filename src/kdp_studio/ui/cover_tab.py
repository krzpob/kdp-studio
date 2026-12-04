"""Okładka z opcjami (FR-25, UI-7; FR-15): strony, kolor, tekst na tyle, pas na grzbiecie,
szablon KDP, QA i jakość, potem plan z kosztem i „Potwierdź”.

Te same widżety ma karta „Okładka” i krok okładki w kreatorze (UI-6), każde z własnym
przedrostkiem kluczy. Wartości startowe są z parametrów książki (`manifest.input.cover`),
a bez nich z settings.yaml, jak w poleceniu `cover`. Okładka bez koloru nie woła modeli,
więc taki plan też da się potwierdzić.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import streamlit as st

from kdp_studio.book_input import BookInput, CoverInput
from kdp_studio.config import AppConfig
from kdp_studio.pipeline.book import find_page
from kdp_studio.services.cover import CoverRequest, cover_plan
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import COVER_STATUS, badge, plain
from kdp_studio.ui.redo import NoteProgress, RedoKind, image_options, plan_box

NOUN = ("okładkę", "okładki", "okładek")
FREE = "Okładka bez koloru: program składa szkic bez wywołań API, bez kosztu."
COVER = RedoKind("cover", "cover", "cover", NOUN, "Okładka", "z ponowieniami", free=FREE)
AUTO = "auto"  # strona przodu, którą wybierze program albo model z wizją


def ready_pages(state: BookState) -> list[str]:
    """Strony, z których może powstać okładka: gotowe, z plikiem strony."""
    return [p.info.name for p in state.pages if p.info.status == "ok" and p.final is not None]


def _page_name(state: BookState, value: str | int | None) -> str | None:
    if value is None:
        return None
    page = find_page(state.manifest, str(value))
    return None if page is None else page.name


def _keep(key: str, allowed: Sequence[Any], default: Any) -> None:
    """Wartość startowa widżetu wyboru; stara wartość spoza listy (inna książka) znika."""
    value = st.session_state.get(key, default)
    if isinstance(value, list):
        value = [item for item in value if item in allowed]
    elif value not in allowed:
        value = default
    st.session_state[key] = value


def cover_options(
    kind: RedoKind, config: AppConfig, state: BookState, busy: bool
) -> tuple[Any, ...]:
    """Opcje polecenia `cover`; zwraca (qa, jakość, kolor, wybór modelem, przód, miniatury,
    tekst na tyle, pas na grzbiecie, szablon)."""
    section = state.manifest.input.cover or CoverInput()
    settings = config.settings.cover
    qa, quality = image_options(
        kind,
        config,
        settings.qa if section.qa is None else section.qa,
        section.image_quality,
        busy,
    )
    toggles = {
        "color": ("Kolor z modelu obrazu", section.color, settings.colorize),
        "select": ("Strony wybiera model z wizją", section.select_pages, settings.select_pages),
        "back_text": ("Opis książki na tyle", section.back_text, settings.back_text),
        "spine_band": ("Pas koloru na grzbiecie", section.spine_band, settings.spine_band.enabled),
    }
    values: dict[str, bool] = {}
    with st.container(horizontal=True):
        for name, (label, given, default) in toggles.items():
            key = kind.key(name)
            st.session_state.setdefault(key, default if given is None else given)
            st.toggle(label, key=key, disabled=busy)
            values[name] = bool(st.session_state[key])
    pages = ready_pages(state)
    page_key, thumbs_key = kind.key("page"), kind.key("thumbs")
    _keep(page_key, [AUTO, *pages], _page_name(state, section.page) or AUTO)
    given_thumbs = [_page_name(state, value) for value in section.thumbnails or []]
    _keep(thumbs_key, pages, [name for name in given_thumbs if name is not None])
    with st.container(horizontal=True):
        st.selectbox(
            "Strona na przodzie",
            [AUTO, *pages],
            key=page_key,
            format_func=lambda name: "wybierze program" if name == AUTO else name,
            disabled=busy,
        )
        st.multiselect(
            "Miniatury na tyle (3 albo 4)",
            pages,
            key=thumbs_key,
            max_selections=4,
            placeholder="wybierze program",
            disabled=busy,
        )
    template_key = kind.key("template")
    st.session_state.setdefault(template_key, section.template or "")
    st.text_input(
        "Szablon okładki z KDP (ścieżka do pliku PNG, nieobowiązkowy)",
        key=template_key,
        placeholder="np. ~/Downloads/PAPERBACK_8.5x11_52_BW_WHITE_….png",
        help="Program sprawdzi, czy wymiary okładki zgadzają się z szablonem z kalkulatora KDP.",
        disabled=busy,
    )
    page = str(st.session_state[page_key])
    thumbs = tuple(str(name) for name in st.session_state[thumbs_key])
    template = str(st.session_state[template_key]).strip()
    if values["select"] and page != AUTO and thumbs:
        st.caption("Przód i miniatury są wybrane ręcznie, więc model z wizją ich nie zmieni.")
    return (
        qa,
        quality,
        values["color"],
        values["select"],
        None if page == AUTO else page,
        thumbs,
        values["back_text"],
        values["spine_band"],
        template,
    )


def cover_request(state: BookState, values: tuple[Any, ...]) -> CoverRequest:
    qa, quality, color, select, page, thumbs, back_text, spine_band, template = values
    section = state.manifest.input.cover or CoverInput()
    cover = CoverInput(
        qa=qa,
        image_quality=quality,
        max_cost=section.max_cost,
        color=color,
        select_pages=select,
        page=page,
        thumbnails=list(thumbs) or None,
        back_text=back_text,
        spine_band=spine_band,
        template=str(Path(template).expanduser()) if template else None,
    )
    return CoverRequest(book=state.path, values=BookInput(cover=cover))


def cover_box(
    kind: RedoKind,
    state: BookState,
    heading: str,
    busy: bool,
    on_start: Callable[[], None] = lambda: None,
) -> None:
    """Ramka okładki: opcje, plan z kosztem i potwierdzenie."""
    plan_box(
        kind,
        state,
        heading,
        (),
        busy,
        options=lambda config: cover_options(kind, config, state, busy),
        request=lambda values: cover_request(state, values),
        plan=lambda config, req: cover_plan(config, req, NoteProgress()),
        help_text="Przód z pokolorowanej strony z tytułem, tył i grzbiet od modelu, cover.pdf "
        "w CMYK do KDP. Okładka powstaje od nowa przy każdym uruchomieniu.",
        on_start=on_start,
        confirm="zrób okładkę",
    )


def cover_summary(state: BookState) -> None:
    """Stan obecnej okładki: strony, wybór i QA."""
    cover = state.manifest.cover
    if cover is None:
        return
    how = {"manual": "wybrane ręcznie", "default": "domyślne", "vision": "wybrał model z wizją"}
    text = plain(
        f"Przód: {cover.front_page}, miniatury: {', '.join(cover.thumbnails)} "
        f"({how[cover.selection]})"
    )
    st.markdown(f"{badge(COVER_STATUS[cover.status])} {text}")
    if cover.selection_info is not None and cover.selection_info.reason:
        st.caption(plain(f"Model z wizją: {cover.selection_info.reason}"))
    if cover.qa is not None and not cover.qa.passed:
        st.warning(plain(f"QA okładki: {cover.qa.summary()}"))
    if cover.error is not None:
        st.error(plain(cover.error))
