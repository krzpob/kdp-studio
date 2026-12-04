"""Kreator książki (FR-25, UI-6, zasada 7 z docs/ui.md): kroki FR-17 po kolei, bez `generate`.

Stan kroków czyta `wizard_steps()` z plików książki, więc otwarta książka zawsze pokazuje
pierwszy niedokończony krok. Płatny krok startuje dopiero po planie z kosztem i „Potwierdź”
(`redo.plan_box`), w osobnym procesie jak pozostałe kroki (UI-3). Po kroku panel kroku
pokazuje wynik z trzema wyjściami: popraw, powtórz i dalej. Limity kosztu kroków są
z parametrów książki (`manifest.input`), nie z settings.yaml, bo formularz ustawia jeden
limit dla całej książki.
"""

from __future__ import annotations

from typing import Any

import streamlit as st

from kdp_studio.book_input import BookInput, CoverInput, SectionInput
from kdp_studio.services.common import read_config
from kdp_studio.services.cover import CoverRequest, cover_plan
from kdp_studio.services.errors import AppError
from kdp_studio.services.finalize import FinalizeRequest
from kdp_studio.services.front_matter import FrontMatterRequest, front_matter_plan
from kdp_studio.services.images import ImagesRequest, images_plan
from kdp_studio.services.state import (
    BookState,
    WizardKey,
    WizardStep,
    current_step,
    wizard_steps,
)
from kdp_studio.ui.ideas_tab import REDO_SELECT_KEY
from kdp_studio.ui.labels import Label, badge, plain
from kdp_studio.ui.redo import PAGES, NoteProgress, RedoKind, image_options, plan_box
from kdp_studio.ui.step_panel import Actions, step_runner
from kdp_studio.ui.step_runner import StepRun

# Stałe klucze widżetów (NFR-14).
WIZARD_KEY = "wizard"
FIX_KEY = "wizard_fix"
REPEAT_KEY = "wizard_repeat"
FINALIZE_KEY = "wizard_finalize"
DONE_KEY = "wizard_done"  # komunikat o gotowej książce
_REDO_KEY = "wizard_redo"  # (książka, krok): „Powtórz” kroku, który jest już zrobiony

TITLES: dict[WizardKey, str] = {
    "ideas": "Pomysły",
    "images": "Grafiki",
    "front-matter": "Strony wstępne",
    "finalize": "Składanie",
    "cover": "Okładka",
}
# Krok procesu (`step_process.STEPS`) → krok kreatora, do którego należy jego wynik.
OF_STEP: dict[str, WizardKey] = {
    "new-book": "ideas",
    "ideas": "ideas",
    "images": "images",
    "front-matter": "front-matter",
    "finalize": "finalize",
    "cover": "cover",
}


def _kind(key: WizardKey, step: str, noun: tuple[str, str, str], retries: str) -> RedoKind:
    return RedoKind(
        f"wizard_{key.replace('-', '_')}", step, f"wizard_{key}", noun, TITLES[key], retries
    )


IMAGES = _kind("images", "images", ("stronę", "strony", "stron"), "z ponowieniami QA")
FRONT = _kind("front-matter", "front-matter", ("stronę", "strony", "stron"), "z ponowieniami")
COVER = _kind("cover", "cover", ("okładkę", "okładki", "okładek"), "z ponowieniami")


def wizard(state: BookState, run: StepRun | None, running: bool, busy: bool) -> None:
    """Pasek kroków i ramka kroku do zrobienia. Wynik ostatniego kroku ma pierwszeństwo:
    dopóki jest na stronie, wybór należy do jego przycisków."""
    try:
        config = read_config()
    except AppError as e:
        for line in e.errors:
            st.error(plain(line))
        return
    steps = wizard_steps(state.manifest, config.settings.interior.pdf)
    current = current_step(steps)
    with st.container(border=True, key=WIZARD_KEY):
        st.markdown(" → ".join(_step_badge(step, current) for step in steps))
        if running or run is not None:
            return  # postęp albo wynik z przyciskami kreatora są w panelu kroku
        redo = st.session_state.get(_REDO_KEY)
        if redo is not None and redo[0] == str(state.path):
            _step_box(state, redo[1], busy, redo=True)
        elif current is None:
            st.container(key=DONE_KEY).success(
                "Książka jest gotowa: strony, interior.pdf i okładka (jeśli była w "
                "parametrach). A+ Content robi kdp\\-studio aplus."
            )
        else:
            _step_box(state, current.key, busy, redo=False)


def _step_badge(step: WizardStep, current: WizardStep | None) -> str:
    title = TITLES[step.key]
    label: Label
    if step.status == "done":
        label = ("green", f"{title} ✓")
    elif step.status == "skipped":
        label = ("gray", f"{title}: pominięte")
    elif current is not None and step.key == current.key:
        label = ("blue", f"{title}: teraz")
    else:
        label = ("gray", title)
    return badge(label)


def _step_box(state: BookState, key: WizardKey, busy: bool, *, redo: bool) -> None:
    if key == "images":
        _images(state, busy)
    elif key == "front-matter":
        _front_matter(state, busy, redo)
    elif key == "finalize":
        _finalize(state, busy)
    elif key == "cover":
        _cover(state, busy)
    if redo:
        st.button("Anuluj powtórzenie", key="wizard_redo_cancel", on_click=_forget_redo)


def _images(state: BookState, busy: bool) -> None:
    manifest = state.manifest
    image = manifest.providers.image
    missing = [p.info.name for p in state.pages if p.info.status not in ("raw_ok", "ok")]

    def request(values: tuple[Any, ...]) -> ImagesRequest:
        qa, quality = values
        inp = BookInput.model_validate(
            {"qa": qa, "image_quality": quality, "max_cost": manifest.input.max_cost}
        )
        return ImagesRequest(book=state.path, values=inp)

    plan_box(
        IMAGES,
        state,
        f"**Krok 2: grafiki stron** ({plain(str(len(missing)))} do zrobienia)",
        tuple(missing),
        busy,
        options=lambda config: image_options(
            IMAGES, config, manifest.input.qa, None if image is None else image.quality, busy
        ),
        request=request,
        plan=lambda config, req: images_plan(config, req),
        help_text="Jedna grafika na stronę z jej pomysłu. Zanim zapłacisz, możesz jeszcze "
        "poprawić pomysły na karcie „Pomysły”.",
    )


def _front_matter(state: BookState, busy: bool, redo: bool) -> None:
    section = state.manifest.input.front_matter or SectionInput()

    def request(values: tuple[Any, ...]) -> FrontMatterRequest:
        qa, quality = values
        section_input = SectionInput(qa=qa, image_quality=quality, max_cost=section.max_cost)
        inp = BookInput(front_matter=section_input)
        return FrontMatterRequest(book=state.path, values=inp, redo=redo)

    plan_box(
        FRONT,
        state,
        f"**Krok 3: strony wstępne{' od nowa' if redo else ''}**",
        ("redo",) if redo else (),
        busy,
        options=lambda config: image_options(
            FRONT, config, section.qa, section.image_quality, busy
        ),
        request=request,
        plan=lambda config, req: front_matter_plan(config, req),
        help_text="Strona 1 (tytułowa albo „This book belongs to…”), prawa autorskie "
        "i instrukcja. Napisy wpisuje program, model rysuje tylko grafikę.",
        on_start=_forget_redo,
    )


def _cover(state: BookState, busy: bool) -> None:
    section = state.manifest.input.cover or CoverInput()

    def request(values: tuple[Any, ...]) -> CoverRequest:
        qa, quality = values
        inp = BookInput(cover=CoverInput(qa=qa, image_quality=quality, max_cost=section.max_cost))
        return CoverRequest(book=state.path, values=inp)

    plan_box(
        COVER,
        state,
        "**Krok 5: okładka**",
        (),
        busy,
        options=lambda config: image_options(
            COVER, config, section.qa, section.image_quality, busy
        ),
        request=request,
        plan=lambda config, req: cover_plan(config, req, NoteProgress()),
        help_text="Przód z pokolorowanej strony z tytułem, tył i grzbiet od modelu, "
        "cover.pdf w CMYK do KDP.",
        on_start=_forget_redo,
    )


def _finalize(state: BookState, busy: bool) -> None:
    with st.container(border=True, key="wizard_finalize_box"):
        st.markdown("**Krok 4: składanie książki**")
        st.caption(
            "Gotowe strony, strony wstępne, interior.pdf, opis KDP, cena i canva.md. Bez "
            "wywołań API i bez kosztów. Druk zmienisz na karcie „Składanie”."
        )
        st.button(
            "Złóż książkę",
            key=FINALIZE_KEY,
            type="primary",
            on_click=_start_finalize,
            args=(state,),
            disabled=busy,
        )


def _start_finalize(state: BookState) -> None:
    _forget_redo()
    request = FinalizeRequest(book=state.path)
    step_runner().start(state.path, "finalize", request)


def _forget_redo() -> None:
    st.session_state.pop(_REDO_KEY, None)


# --- Wyjścia po kroku: popraw, powtórz, dalej --------------------------------------------------


def wizard_actions(
    state: BookState, tabs_key: str, fix: dict[WizardKey, str], repeat: dict[WizardKey, str]
) -> Actions:
    """Przyciski „Popraw” i „Powtórz” dla panelu kroku; „Dalej” rysuje panel (zamknięcie).
    `fix` i `repeat`: karty strony książki (klucz `tabs_key`), które otwierają przyciski."""

    def actions(run: StepRun) -> None:
        key = OF_STEP.get(run.step)
        if key is None:
            return
        st.button(
            "Popraw",
            key=FIX_KEY,
            icon=":material/edit:",
            on_click=_fix,
            args=(tabs_key, fix[key]),
            help=_FIX_HELP[key],
        )
        st.button(
            "Powtórz",
            key=REPEAT_KEY,
            icon=":material/replay:",
            on_click=_repeat,
            args=(state, key, tabs_key, repeat[key]),
            help=_REPEAT_HELP[key],
        )

    return actions


_FIX_HELP: dict[WizardKey, str] = {
    "ideas": "Karta „Pomysły”: sceny, tytuły i metadane przed płatnymi grafikami.",
    "images": "Karta „Pomysły”: popraw scenę strony, potem wygeneruj ją ponownie.",
    "front-matter": "Karta „Metadane i opis”: tytuł na stronie tytułowej i okładce.",
    "finalize": "Karta „Składanie”: druk jednostronny albo dwustronny.",
    "cover": "Karta „Metadane i opis”: tytuł i podtytuł na okładce.",
}
_REPEAT_HELP: dict[WizardKey, str] = {
    "ideas": "Wybiera wszystkie pomysły modelu do wymiany; odznacz te, które zostają.",
    "images": "Zaznacza wszystkie strony w galerii; odznacz te, które zostają.",
    "front-matter": "Nowe grafiki stron wstępnych, po planie z kosztem.",
    "finalize": "Składa książkę jeszcze raz.",
    "cover": "Nowa okładka, po planie z kosztem.",
}


def _fix(tabs_key: str, tab: str) -> None:
    st.session_state[tabs_key] = tab


def _repeat(state: BookState, key: WizardKey, tabs_key: str, tab: str) -> None:
    """Cały krok jeszcze raz. Dla pomysłów i grafik to wybór wszystkich pozycji w ramce
    UI-4/UI-5, z której można część odznaczyć; płatny krok i tak startuje po planie."""
    step_runner().close(state.path)
    if key == "ideas" and state.ideas is not None:
        st.session_state[REDO_SELECT_KEY] = [
            idea.id for idea in state.ideas.pages if idea.source == "model"
        ]
        st.session_state[tabs_key] = tab
    elif key == "images":
        for page in state.pages:
            st.session_state[PAGES.item(page.info.name)] = True
        st.session_state[tabs_key] = tab
    elif key == "finalize":
        _start_finalize(state)
    else:
        st.session_state[_REDO_KEY] = (str(state.path), key)
