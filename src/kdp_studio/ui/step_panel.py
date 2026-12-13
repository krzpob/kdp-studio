"""Kroki na stronie książki (FR-25, UI-3): formularz składania, postęp, „Stop” i wynik."""

from __future__ import annotations

from collections.abc import Callable

import streamlit as st

from kdp_studio.book_input import BookInput
from kdp_studio.observability import format_duration
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.services.aplus import AplusResult
from kdp_studio.services.cover import CoverResult
from kdp_studio.services.errors import AppError
from kdp_studio.services.finalize import FinalizeRequest, FinalizeResult
from kdp_studio.services.front_matter import FrontMatterResult, RemoveBelongsToResult
from kdp_studio.services.ideas import RedoIdeasResult
from kdp_studio.services.images import ImagesResult
from kdp_studio.services.market_copy import MarketCopyResult
from kdp_studio.services.new_book import NewBookResult
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import (
    STEP_CRASHED,
    STEP_DONE,
    STEP_ERRORS,
    STEP_NAMES,
    STEP_PARTIAL,
    STEP_STOPPED,
    Label,
    badge,
    plain,
    printing,
)
from kdp_studio.ui.published import force_box
from kdp_studio.ui.step_runner import Interrupted, Outcome, StepRun, StepRunner
from kdp_studio.validation import plural

# Stałe klucze: po nich wskazują widżety testy i scenariusze przeglądarkowe (NFR-14).
PANEL_KEY = "step_panel"
OUTCOME_KEY = "step_outcome"
STOP_KEY = "step_stop"
CLOSE_KEY = "step_close"
SIDED_KEY = "finalize_sided"
FINALIZE_KEY = "finalize_start"
_SIDED_FOR = "finalize_sided_for"  # książka i jej tryb druku, dla których ustawiono wybór
REFRESH_S = 1.0


@st.cache_resource
def step_runner() -> StepRunner:
    """Przebiegi kroków, wspólne dla wszystkich sesji przeglądarki."""
    return StepRunner()


def finalize_tab(state: BookState, busy: bool) -> None:
    """Krok 3 (FR-17, FR-22). `busy`: na książce trwa jakiś krok."""
    st.markdown(
        "Gotowe strony z obecnych grafik, strony wstępne, `interior.pdf`, opis KDP, cena "
        "i `canva.md`. Bez wywołań API i bez kosztów. Zmiana druku zmienia liczbę stron, "
        "a czasem też margines i grzbiet okładki."
    )
    single_sided = state.manifest.input.single_sided
    # Wybór zaczyna od trybu z manifestu. Bez tego stary wybór, np. po zmianie druku w CLI
    # albo z innej książki, po cichu zmieniłby druk.
    shown = (state.path, single_sided)
    if SIDED_KEY not in st.session_state or st.session_state.get(_SIDED_FOR) != shown:
        st.session_state[SIDED_KEY] = single_sided
        st.session_state[_SIDED_FOR] = shown

    def start() -> None:
        values = BookInput(single_sided=st.session_state[SIDED_KEY])
        request = FinalizeRequest(book=state.path, values=values, force=forced)
        step_runner().start(state.path, "finalize", request)

    st.radio(
        "Druk", [True, False], format_func=printing, key=SIDED_KEY, horizontal=True, disabled=busy
    )
    forced = False
    allowed = True
    if st.session_state[SIDED_KEY] != single_sided:  # FR-28: zmiana druku opublikowanej
        allowed = forced = force_box(
            state,
            "finalize",
            "zmiana druku zmienia liczbę stron, grzbiet i okładkę, a KDP sprawdzi książkę od nowa.",
            busy,
        )
    st.button(
        "Złóż książkę",
        key=FINALIZE_KEY,
        type="primary",
        on_click=start,
        disabled=busy or not allowed,
    )
    if busy:
        st.caption("Książka jest zajęta: poczekaj na koniec trwającego kroku.")


Actions = Callable[[StepRun], None]


def step_panel(run: StepRun, running: bool, actions: Actions | None = None) -> None:
    """Trwający albo ostatni krok książki. `running` pochodzi sprzed odczytu stanu książki.

    `actions` rysuje przyciski kreatora (UI-6) przed zamknięciem wyniku, który wtedy nazywa
    się „Dalej”; klucz zamknięcia jest ten sam, bo po nim scenariusze poznają koniec kroku."""
    with st.container(border=True, key=PANEL_KEY):
        if running:
            _running(run)
        else:
            _finished(run, actions)


@st.fragment(run_every=REFRESH_S)
def _running(run: StepRun) -> None:
    if not run.running:
        st.rerun()  # cała strona: nowy stan książki, galeria i przyciski
    st.markdown(f"**{STEP_NAMES[run.step]}** {badge(('blue', 'trwa'))}")
    part = run.part
    if part is not None and part.total:
        text = plain(f"{part.label}: {part.done} z {part.total}")
        st.progress(part.done / part.total, text=text)
    if run.messages:
        st.caption(plain(run.messages[-1].text))
    st.button(
        "Zatrzymuję…" if run.stopping else "Stop",
        key=STOP_KEY,
        icon=":material/stop_circle:",
        on_click=run.stop,
        disabled=run.stopping,
        help="Kończy krok. To, co już zrobił, zostaje, a kolejne uruchomienie zrobi resztę.",
    )


def _finished(run: StepRun, actions: Actions | None) -> None:
    outcome = run.outcome
    assert outcome is not None
    details = []
    if run.duration_s is not None:
        details.append(format_duration(run.duration_s))
    if run.cost_usd is not None:
        details.append(f"koszt {format_usd(run.cost_usd)}")
    text = plain(" · ".join(details))
    with st.container(key=OUTCOME_KEY):
        st.markdown(f"**{STEP_NAMES[run.step]}** {badge(_label(outcome))} {text}")
    _outcome(outcome)
    warnings = [message.text for message in run.messages if message.level == "warning"]
    if warnings:
        st.warning("\n".join(f"- {plain(line)}" for line in warnings))
    if run.messages:
        with st.expander("Przebieg"):
            st.code("\n".join(message.text for message in run.messages), language=None)
    with st.container(horizontal=True):
        if actions is not None:
            actions(run)
        st.button(
            "Zamknij" if actions is None else "Dalej",
            key=CLOSE_KEY,
            icon=None if actions is None else ":material/arrow_forward:",
            on_click=step_runner().close,
            args=(run.book,),
        )


def _label(outcome: Outcome) -> Label:
    if isinstance(outcome, AppError):
        return STEP_ERRORS[type(outcome)]
    if isinstance(outcome, Interrupted):
        return STEP_STOPPED if outcome.stopped else STEP_CRASHED
    return STEP_DONE if outcome.complete else STEP_PARTIAL


def _outcome(outcome: Outcome) -> None:
    """Wynik usługi albo powód, dla którego go nie ma."""
    if isinstance(outcome, AppError):
        for line in outcome.errors:
            st.error(plain(line))
    elif isinstance(outcome, Interrupted) and outcome.stopped:
        st.info("To, co krok zdążył zrobić, zostało. Kolejne uruchomienie zrobi resztę.")
    elif isinstance(outcome, Interrupted):
        st.error(
            f"Proces kroku zakończył się bez wyniku (kod {outcome.exit_code}). Szczegóły są "
            "w terminalu, w którym działa kdp\\-studio ui."
        )
    elif isinstance(outcome, FinalizeResult):
        pages = plural(outcome.pages_ok, "gotowa strona", "gotowe strony", "gotowych stron")
        interior = outcome.interior
        if interior is None:
            text = f"{pages}, bez nowego interior.pdf."
        else:
            count = plural(interior.pages, "strona", "strony", "stron")
            text = f"{pages}. {interior.file}: {count}, druk {printing(interior.single_sided)}."
        st.markdown(plain(text))
    elif isinstance(outcome, ImagesResult):
        text = f"Nowe grafiki: {plural(len(outcome.ok), 'strona', 'strony', 'stron')}"
        if outcome.ok:
            text += f" ({', '.join(outcome.ok)})"
        if outcome.failed:
            text += f"; nieudane: {', '.join(outcome.failed)}"
        if outcome.rejected:
            text += f"; QA odrzuciło {plural(outcome.rejected, 'próbę', 'próby', 'prób')}"
        st.markdown(plain(text + "."))
        for line in outcome.errors:
            st.error(plain(line))
        if outcome.ok:
            st.caption("Przed drukiem złóż książkę od nowa: gotowe strony powstają z grafik.")
    elif isinstance(outcome, RedoIdeasResult):
        for idea in outcome.ideas:
            where = idea.page or "zapas"
            st.markdown(plain(f"{idea.id} ({where}): {idea.title}: {idea.scene}"))
        if outcome.redone:
            st.caption(
                plain(
                    f"Strony {', '.join(outcome.redone)} mają nowy pomysł, ale starą grafikę. "
                    "Nową da krok grafik: zaznacz je w galerii stron (Wygeneruj ponownie)."
                )
            )
    elif isinstance(outcome, NewBookResult):
        reserve = plural(outcome.reserve, "pomysł", "pomysły", "pomysłów")
        pages = plural(outcome.pages, "strona", "strony", "stron")
        st.markdown(plain(f"„{outcome.title}”: {pages} i {reserve} w zapasie dla QA."))
    elif isinstance(outcome, MarketCopyResult):
        done = {"strony": True, "okładka": outcome.cover, "A+": outcome.aplus}
        ready = ", ".join(name for name, ok in done.items() if ok)
        st.markdown(plain(f"„{outcome.title}”, rynek {outcome.market}. Gotowe: {ready}."))
        st.caption("Przed publikacją przeczytaj tytuł, opis i teksty A+: napisał je model.")
    elif isinstance(outcome, FrontMatterResult):
        made = ", ".join(outcome.pages) or "bez nowych grafik"
        text = f"Strony wstępne: {made}"
        if outcome.failed:
            text += f"; bez gotowego pliku: {', '.join(outcome.failed)}"
        st.markdown(plain(text + "."))
        for line in outcome.errors:
            st.error(plain(line))
    elif isinstance(outcome, RemoveBelongsToResult):
        st.markdown(
            "Strona „This book belongs to…” usunięta; surowa grafika zostaje w raw/."
            if outcome.removed
            else "Książka nie miała strony „This book belongs to…”."
        )
    elif isinstance(outcome, CoverResult):
        thumbnails = ", ".join(outcome.thumbnails)
        text = f"Przód: {outcome.front_page}, miniatury z tyłu: {thumbnails}"
        if outcome.pdf is not None:
            text += f". Plik do KDP: {outcome.pdf}"
        st.markdown(plain(text + "."))
        for line in outcome.errors:
            st.error(plain(line))
    elif isinstance(outcome, AplusResult):
        state = "zapisane" if outcome.written_images else "aktualne, bez zmian"
        st.markdown(
            plain(f"Grafiki A+: {outcome.files} ({state}), teksty: {outcome.texts_source}.")
        )
        if outcome.provider_error is not None:
            st.error(plain(outcome.provider_error))
        for line in outcome.problems:
            st.error(plain(line))
