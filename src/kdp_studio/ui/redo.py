"""Wygeneruj ponownie (FR-25, UI-4): zaznaczone strony i kolumny A+, plan z kosztem, potwierdzenie.

Plan liczy usługa w procesie strony (`images_plan()`, `aplus_plan()`, #90), bez wywołań API
i bez zmian w plikach. Płatny krok startuje dopiero przyciskiem „Potwierdź” pod planem
(zasada 4 z `docs/ui.md`), w osobnym procesie jak składanie (UI-3).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, get_args

import streamlit as st

from kdp_studio.book_input import BookInput
from kdp_studio.config import AppConfig, ImageQuality
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.plan import StepPlan
from kdp_studio.services.aplus import AplusRequest, aplus_plan, previous_options
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.images import ImagesRequest, images_plan
from kdp_studio.services.state import BookState
from kdp_studio.ui.book_limit import limit_editor
from kdp_studio.ui.labels import calls_text, cost_range, plain
from kdp_studio.ui.step_panel import step_runner
from kdp_studio.validation import plural

QUALITIES: tuple[str, ...] = get_args(ImageQuality)


class NoteProgress:
    """Port `Progress` dla planu: komunikaty usługi trafiają pod plan, nie w losowe miejsce."""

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
class RedoKind:
    """Strony (`images --redo`) albo kolumny A+ (`aplus --redo-feature`)."""

    prefix: str  # początek kluczy widżetów (NFR-14)
    step: str  # krok z `step_process.STEPS`
    item_key: str  # klucz pola wyboru jednej pozycji: `<item_key>_<pozycja>`
    noun: tuple[str, str, str]  # strona, strony, stron
    title: str = "Wygeneruj ponownie"  # nagłówek ramki
    retries: str = "z ponowieniami QA"  # skąd górna granica kosztu
    purpose: str = "do ponownego wygenerowania"  # podpowiedź, gdy nic nie jest zaznaczone
    # Krok, który ma sens także bez wywołań API (okładka bez koloru, A+ z gotowymi tekstami):
    # tekst planu bez wywołań, a „Potwierdź” zostaje aktywne. None: taki plan nic nie robi.
    free: str | None = None

    def key(self, suffix: str) -> str:
        return f"{self.prefix}_{suffix}"

    def item(self, item: str) -> str:
        return f"{self.item_key}_{item}"


PAGES = RedoKind("redo_pages", "images", "redo_page", ("stronę", "strony", "stron"))
FEATURES = RedoKind("redo_features", "aplus", "redo_feature", ("kolumnę", "kolumny", "kolumn"))


def select_box(kind: RedoKind, item: str, disabled: bool) -> None:
    """Pole wyboru pozycji w galerii."""
    st.checkbox("Wygeneruj ponownie", key=kind.item(item), disabled=disabled)


def selected(kind: RedoKind, items: Sequence[str]) -> list[str]:
    return [item for item in items if st.session_state.get(kind.item(item))]


def pages_box(state: BookState, busy: bool) -> None:
    """Nad galerią stron: wybrane strony, opcje, plan i potwierdzenie."""
    chosen = selected(PAGES, [page.info.name for page in state.pages])
    manifest = state.manifest
    image = manifest.providers.image

    def request(values: tuple[Any, ...]) -> ImagesRequest:
        qa, quality = values
        inp = BookInput.model_validate({"qa": qa, "image_quality": quality})
        return ImagesRequest(book=state.path, redo=chosen, values=inp)

    box(
        PAGES,
        state,
        chosen,
        busy,
        options=lambda config: image_options(
            PAGES, config, manifest.input.qa, None if image is None else image.quality, busy
        ),
        request=request,
        plan=lambda config, req: images_plan(config, req),
        help_text="Nowa grafika z tego samego pomysłu zastępuje obecną w raw/. Próby "
        "odrzucone przez QA zostają w rejected/.",
        clear=lambda: _uncheck(PAGES, chosen),
    )


def features_box(state: BookState, busy: bool) -> None:
    """Nad grafikami kolumn A+: wybrane kolumny, opcje, plan i potwierdzenie."""
    chosen = selected(FEATURES, [str(f.info.column) for f in state.features])
    entries = state.features
    old_qa = any(f.info.qa is not None for f in entries)

    def request(values: tuple[Any, ...]) -> AplusRequest:
        qa, quality = values
        options = previous_options(state.manifest).model_copy(
            update={"qa": qa, "image_quality": quality}
        )
        return AplusRequest(
            book=state.path,
            redo_features=sorted(int(column) for column in chosen),
            values=BookInput(aplus=options),
        )

    box(
        FEATURES,
        state,
        chosen,
        busy,
        options=lambda config: image_options(
            FEATURES,
            config,
            old_qa if entries else None,
            entries[0].info.quality if entries else None,
            busy,
        ),
        request=request,
        plan=lambda config, req: aplus_plan(config, req, NoteProgress()),
        help_text="Stara grafika kolumny trafia do aplus/rejected/, pozostałe kolumny zostają.",
        clear=lambda: _uncheck(FEATURES, chosen),
    )


def image_options(
    kind: RedoKind, config: AppConfig, qa: bool | None, quality: str | None, busy: bool
) -> tuple[Any, ...]:
    """QA i jakość grafiki; domyślnie jak poprzednio (manifest), a bez tego settings.yaml."""
    settings = config.settings
    qa_key, quality_key = kind.key("qa"), kind.key("quality")
    st.session_state.setdefault(qa_key, settings.qa if qa is None else qa)
    # Także None: Streamlit potrafi zostawić pusty stan kontrolki, która znikła z karty.
    if st.session_state.get(quality_key) is None:
        st.session_state[quality_key] = quality or settings.image_quality
    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.toggle("Kontrola jakości (QA)", key=qa_key, disabled=busy)
        st.segmented_control(
            "Jakość grafiki", QUALITIES, key=quality_key, required=True, disabled=busy
        )
    return bool(st.session_state[qa_key]), str(st.session_state[quality_key])


def box(
    kind: RedoKind,
    state: BookState,
    chosen: list[str],
    busy: bool,
    *,
    options: Callable[[AppConfig], tuple[Any, ...]],
    request: Callable[[tuple[Any, ...]], Any],
    plan: Callable[[AppConfig, Any], StepPlan],
    help_text: str,
    clear: Callable[[], None],
    confirm: str = "wygeneruj",
) -> None:
    """Ramka płatnego kroku: wybór, opcje (`options` rysuje widżety i zwraca wartości), plan
    z kosztem i potwierdzenie. Zmiana wyboru albo opcji chowa plan."""
    if not chosen:
        st.caption(
            plain(
                f"Zaznacz {kind.noun[1]} {kind.purpose}, a pokażę plan i szacowany "
                "koszt. Nic płatnego nie startuje bez potwierdzenia."
            )
        )
        return
    heading = f"**{kind.title}: {plural(len(chosen), *kind.noun)}** " + plain(
        f"({', '.join(chosen)})"
    )
    plan_box(
        kind,
        state,
        heading,
        tuple(chosen),
        busy,
        options=options,
        request=request,
        plan=plan,
        help_text=help_text,
        on_start=clear,
        confirm=confirm,
    )


def plan_box(
    kind: RedoKind,
    state: BookState,
    heading: str,
    selection: tuple[str, ...],
    busy: bool,
    *,
    options: Callable[[AppConfig], tuple[Any, ...]],
    request: Callable[[tuple[Any, ...]], Any],
    plan: Callable[[AppConfig, Any], StepPlan],
    help_text: str,
    on_start: Callable[[], None] = lambda: None,
    confirm: str = "wygeneruj",
    allowed: Callable[[tuple[Any, ...]], bool] = lambda values: True,
    run_on: Callable[[StepPlan], Path] | None = None,
    on_target: Callable[[Path], None] = lambda target: None,
) -> None:
    """Opcje płatnego kroku, „Pokaż plan i koszt”, plan i „Potwierdź” (zasada 4 z docs/ui.md).
    `heading` to Markdown nagłówka ramki, `selection` to wybór, którego zmiana chowa plan.
    `allowed` False (np. opublikowana książka bez „Zmieniam mimo publikacji”, FR-28) wyłącza
    przycisk planu. `run_on`: katalog kroku, gdy to nie ta książka (kopia na inny rynek,
    FR-29); dostaje go też `on_target` po starcie."""
    try:
        config = read_config()
    except AppError as e:
        for line in e.errors:
            st.error(plain(line))
        return
    asked_key = kind.key("asked")
    with st.container(border=True, key=kind.prefix):
        st.markdown(heading)
        st.caption(plain(help_text))
        values = options(config)
        wanted = (str(state.path), selection, *values)
        if st.session_state.get(asked_key) == _ASKED:
            # Plan dla tego, co jest wybrane teraz: kliknięcie mogło przyjść w trakcie
            # odświeżania po zmianie wyboru, a wtedy wartości z jego rysowania są stare.
            st.session_state[asked_key] = wanted
        if st.session_state.get(asked_key) != wanted:
            st.button(
                "Pokaż plan i koszt",
                key=kind.key("plan"),
                icon=":material/request_quote:",
                on_click=_ask,
                args=(asked_key,),
                disabled=busy or not allowed(values),
            )
            return
        try:
            req = request(values)
            step_plan = plan(config, req)
        except AppError as e:
            for line in e.errors:
                st.error(plain(line))
            st.button("Anuluj", key=kind.key("cancel"), on_click=_forget, args=(asked_key,))
            return
        show_plan(kind, step_plan, kind.free)
        if step_plan.api_calls and step_plan.limit_reached:
            limit_editor(state, busy, kind.key("limit"))

        def start() -> None:
            target = state.path if run_on is None else run_on(step_plan)
            step_runner().start(target, kind.step, req)
            on_start()
            on_target(target)
            _forget(asked_key)

        paid = bool(step_plan.api_calls)
        blocked = busy or (step_plan.limit_reached if paid else kind.free is None)
        price = f"za {format_usd(step_plan.cost_usd)}" if paid else "bez kosztu"
        with st.container(horizontal=True):
            st.button(
                f"Potwierdź: {confirm} {price}",
                key=kind.key("confirm"),
                type="primary",
                icon=":material/check:",
                on_click=start,
                disabled=blocked,
            )
            st.button("Anuluj", key=kind.key("cancel"), on_click=_forget, args=(asked_key,))
        if busy:
            st.caption("Książka jest zajęta: poczekaj na koniec trwającego kroku.")


_ASKED = "asked"  # plan zamówiony; wybór, którego dotyczy, ustala następne rysowanie


def _ask(asked_key: str) -> None:
    st.session_state[asked_key] = _ASKED


def _forget(asked_key: str) -> None:
    st.session_state.pop(asked_key, None)


def _uncheck(kind: RedoKind, chosen: Sequence[str]) -> None:
    for item in chosen:
        st.session_state[kind.item(item)] = False


def show_plan(kind: RedoKind, step_plan: StepPlan, empty: str | None = None) -> None:
    """Plan kroku z kosztem, wydatkami i limitem książki; `empty`: tekst planu bez wywołań."""
    with st.container(key=kind.key("cost")):
        if step_plan.items:
            st.table(
                [
                    {
                        "Pozycja": item.name,
                        "Powód": item.reason,
                        "Wywołania": calls_text(item.calls),
                        "Koszt": cost_range(item.cost_usd, item.max_cost_usd),
                    }
                    for item in step_plan.items
                ],
                alt="Plan kroku: pozycje, wywołania API i szacowany koszt",
                hide_index=True,
            )
        spent = step_plan.book_cost_usd
        with st.container(horizontal=True):
            st.metric(
                "Szacowany koszt",
                format_usd(step_plan.cost_usd),
                help=f"Najwyżej {format_usd(step_plan.max_cost_usd)} {kind.retries}.",
            )
            st.metric("Wydano dotąd", format_usd(spent))
            st.metric("Limit książki", format_usd(step_plan.limit_usd))
        after = cost_range(spent + step_plan.cost_usd, spent + step_plan.max_cost_usd)
        st.caption(
            plain(
                f"Książka po kroku: {after} z limitu {format_usd(step_plan.limit_usd)}; ten krok "
                f"najwyżej {format_usd(step_plan.max_cost_usd)} {kind.retries}."
            )
        )
        for note in step_plan.notes:
            st.caption(plain(note))
        if not step_plan.api_calls:
            st.info(plain(empty or "Plan nie ma wywołań API: nie ma czego generować ponownie."))
        elif step_plan.limit_reached:
            st.error(
                "Książka wydała już swój limit kosztu, więc krok nie wystartuje. Podnieś go "
                "polem poniżej albo „Limit kosztu” u góry strony; nowy limit obowiązuje "
                "wszystkie następne kroki."
            )
        elif not step_plan.max_within_limit:
            st.warning("Górna granica przekracza limit: krok może stanąć na limicie kosztu.")
