"""Opublikowana książka w UI (FR-28, UI-8): przycisk „Opublikowano” z formularzem ASIN, ISBN
i daty, znacznik „w sprzedaży” z linkiem do produktu oraz „Popraw” i „Cofnij oznaczenie”.

Zapis to krótka usługa `mark_published()` w procesie strony, jak zapis pomysłów (UI-5), pod
blokadą książki. Błąd danych zostaje w formularzu przy polu, którego dotyczy.
"""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date

import streamlit as st
from streamlit.delta_generator import DeltaGenerator

from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.published import cover_path, interior_path
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.published import (
    PublishedRequest,
    UnpublishRequest,
    mark_published,
    unmark_published,
    url_of,
)
from kdp_studio.services.state import BookState
from kdp_studio.ui.book_limit import Notes
from kdp_studio.ui.labels import PUBLISHED, badge, plain

KEY = "published"  # klucze widżetów (NFR-14): `published_<pole>`
OPEN, ASIN, ISBN, DATE = f"{KEY}_open", f"{KEY}_asin", f"{KEY}_isbn", f"{KEY}_date"
SAVE, RESULT, BADGE = f"{KEY}_save", f"{KEY}_result", f"{KEY}_badge"
EDIT, REMOVE, REMOVE_CONFIRM = f"{KEY}_edit", f"{KEY}_remove", f"{KEY}_remove_confirm"
FORCE = f"{KEY}_force"  # z przedrostkiem karty: `finalize_published_force`, `cover_…`
FORCE_LABEL = "Zmieniam mimo publikacji"
_DIALOG = f"{KEY}_dialog"  # książka, dla której formularz jest otwarty
_ERRORS = f"{KEY}_errors"  # błędy ostatniego zapisu według pola
_FIELDS = {"--asin": ASIN, "--isbn": ISBN, "--date": DATE}


@dataclass(frozen=True)
class _Saved:
    book: str
    lines: list[str] = field(default_factory=list)
    error: bool = False


def force_key(prefix: str) -> str:
    return f"{prefix}_{FORCE}"


def force_box(state: BookState, prefix: str, what: str, busy: bool) -> bool:
    """Pole „Zmieniam mimo publikacji” (odpowiednik `--force`) przy kroku, który blokuje
    publikacja; True, gdy krok może ruszyć. Książka bez publikacji nie ma pola."""
    published = state.manifest.published
    if published is None:
        return True
    st.warning(
        plain(
            f"Książka jest w sprzedaży (ASIN {published.asin}): {what} Po kroku wgraj nowe "
            "pliki do KDP."
        )
    )
    return st.checkbox(FORCE_LABEL, key=force_key(prefix), disabled=busy)


def published_header(state: BookState, busy: bool) -> None:
    """Nagłówek strony książki: przycisk „Opublikowano” albo znacznik „w sprzedaży”."""
    published = state.manifest.published
    book = str(state.path)
    if published is None:
        st.button(
            "Opublikowano",
            key=OPEN,
            icon=":material/storefront:",
            disabled=busy,
            on_click=_open,
            args=(state,),
            help="Książka jest już w KDP: zapisz jej ASIN. Tytuł i podtytuł zostaną "
            "zablokowane, a nowa okładka i zmiana druku będą wymagać potwierdzenia.",
        )
    else:
        url = None
        with suppress(AppError):  # zła konfiguracja: ASIN bez linku, błąd pokazują karty
            url = url_of(read_config(), published)
        asin = f"[{published.asin}]({url})" if url else plain(published.asin)
        isbn = f", ISBN {plain(published.isbn)}" if published.isbn else ""
        with st.container(key=BADGE, horizontal=True, vertical_alignment="center"):
            st.markdown(f"{badge(PUBLISHED)} ASIN {asin}{isbn}, od {published.date.isoformat()}")
            st.button(
                "Popraw",
                key=EDIT,
                icon=":material/edit:",
                disabled=busy,
                on_click=_open,
                args=(state,),
            )
            with st.popover("Cofnij oznaczenie", key=REMOVE, disabled=busy):
                st.write(
                    "Książka przestanie być oznaczona jako opublikowana, a blokady tytułu, "
                    "okładki i druku znikną. Wpis w KDP zostaje bez zmian."
                )
                st.button(
                    "Cofnij oznaczenie",
                    key=REMOVE_CONFIRM,
                    type="primary",
                    on_click=_remove,
                    args=(state,),
                )
    if st.session_state.get(_DIALOG) == book and not busy:
        _form(state)


def _open(state: BookState) -> None:
    """Formularz z wartościami z wpisu (poprawka) albo pusty z dzisiejszą datą."""
    published = state.manifest.published
    st.session_state[_DIALOG] = str(state.path)
    st.session_state[_ERRORS] = {}
    st.session_state[ASIN] = "" if published is None else published.asin
    st.session_state[ISBN] = "" if published is None or published.isbn is None else published.isbn
    st.session_state[DATE] = date.today() if published is None else published.date


def _close() -> None:
    st.session_state.pop(_DIALOG, None)


@st.dialog("Książka opublikowana w KDP", on_dismiss=_close)
def _form(state: BookState) -> None:
    manifest, ideas = state.manifest, state.ideas
    published = manifest.published
    errors: dict[str, list[str]] = st.session_state.get(_ERRORS, {})
    if published is not None:
        title, subtitle = published.title, published.subtitle
    elif ideas is not None:
        title, subtitle = ideas.book.title, ideas.book.subtitle
    else:
        title = subtitle = "?"
    st.markdown(
        "Po zapisie tytuł i podtytuł są zablokowane (KDP ich nie zmieni):  \n"
        f"**{plain(title)}**" + (f"  \n{plain(subtitle)}" if subtitle else "")
    )
    interior = interior_path(state.path).is_file()
    cover = cover_path(state.path, manifest).is_file()
    st.caption(
        plain(
            f"{INTERIOR_FILE}: {'gotowy' if interior else 'brak (np. wnętrze z Canvy)'}; "
            f"cover.pdf: {'gotowy' if cover else 'brak'}. Program zapamięta wgrane pliki, żeby "
            "przypomnieć o wgraniu nowych."
        )
    )
    slots: dict[str, DeltaGenerator] = {}
    st.text_input("ASIN", key=ASIN, max_chars=10, placeholder="B0ABCDEFGH")
    slots[ASIN] = st.empty()
    st.text_input("ISBN (opcjonalny)", key=ISBN, placeholder="978-…")
    slots[ISBN] = st.empty()
    st.date_input("Data publikacji", key=DATE, format="YYYY-MM-DD")
    slots[DATE] = st.empty()
    slots[""] = st.empty()
    # Dialog to fragment: kliknięcie przerysowuje tylko jego, więc po zapisie cała strona
    # musi ruszyć od nowa (`st.rerun()` zamyka też okno), a błędy idą do miejsc przy polach.
    if st.button("Zapisz", key=SAVE, type="primary"):
        errors = _save(state)
        if not errors:
            st.rerun()
    for key, slot in slots.items():
        lines = errors.get(key, [])
        if lines:
            with slot.container():
                for line in lines:
                    st.error(plain(line))


def _save(state: BookState) -> dict[str, list[str]]:
    """Błędy zapisu według pola (pusty słownik: zapisano i okno się zamyka)."""
    notes = Notes()
    day = st.session_state.get(DATE)
    request = PublishedRequest(
        book=state.path,
        asin=str(st.session_state.get(ASIN) or ""),
        isbn=str(st.session_state.get(ISBN) or "") or None,
        date=day.isoformat() if isinstance(day, date) else None,
    )
    try:
        mark_published(read_config(), request, notes)
    except AppError as e:
        by_field: dict[str, list[str]] = {}
        for line in e.errors:
            flag = line.split(":", 1)[0]
            by_field.setdefault(_FIELDS.get(flag, ""), []).append(line)
        st.session_state[_ERRORS] = by_field
        return by_field
    _close()
    st.session_state[RESULT] = _Saved(str(state.path), notes.lines)
    return {}


def _remove(state: BookState) -> None:
    notes = Notes()
    try:
        unmark_published(read_config(), UnpublishRequest(book=state.path), notes)
    except AppError as e:
        st.session_state[RESULT] = _Saved(str(state.path), e.errors, error=True)
        return
    st.session_state[RESULT] = _Saved(str(state.path), notes.lines)


def published_result(state: BookState) -> None:
    """Wynik ostatniego zapisu albo cofnięcia, pod nagłówkiem książki."""
    result = st.session_state.get(RESULT)
    if not isinstance(result, _Saved) or result.book != str(state.path):
        return
    with st.container(key=RESULT):
        text = "\n".join(f"- {plain(line)}" for line in result.lines)
        if result.error:
            st.error(text, title="Nie zapisano")
        else:
            st.success(text)
