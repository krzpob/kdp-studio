"""Strona jednej książki (FR-25): podgląd (UI-2), składanie i cena (UI-3), ponowne generowanie
(UI-4), poprawki pomysłów i opisu (UI-5), kreator kolejnych kroków (UI-6) oraz okładka,
strony wstępne i A+ z opcjami (UI-7).

Książkę wskazuje parametr adresu `?book=<katalog>`. Musi to być nazwa z listy książek w
`UiArgs.output_dir`: link z innej strony nie może otworzyć dowolnego katalogu na dysku,
bo podgląd A+ uruchamia skrypt z pliku HTML książki.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import streamlit as st

from kdp_studio.characters import cast_ids
from kdp_studio.models import BookIdeas
from kdp_studio.pipeline.aplus_preview import PREVIEW_FILE
from kdp_studio.pipeline.book import LOCK_FILE
from kdp_studio.pipeline.canva import CANVA_FILE
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.listing import DESCRIPTION_FILE, KDP_DESCRIPTION_MAX_CHARS
from kdp_studio.pipeline.manifest import CopyrightPage, FrontPage, ManifestPage
from kdp_studio.pipeline.qa import QAResult
from kdp_studio.services.aplus import read_aplus_texts
from kdp_studio.services.errors import AppError
from kdp_studio.services.state import (
    BookState,
    FeatureState,
    LogEvent,
    PageState,
    WizardKey,
    aplus_files,
    book_names,
    book_state,
    kdp_files,
    recent_events,
)
from kdp_studio.ui.add_pages import add_pages_box
from kdp_studio.ui.aplus_tab import aplus_box, preview, texts_editor
from kdp_studio.ui.book_limit import LIMIT_KEY, LIMIT_LABEL, current_limit, limit_editor
from kdp_studio.ui.cover_tab import COVER, cover_box, cover_details, cover_summary
from kdp_studio.ui.downloads import aplus_downloads, download_buttons
from kdp_studio.ui.front_tab import front_boxes
from kdp_studio.ui.ideas_tab import IDEAS_TAB, ideas_tab, metadata_editor
from kdp_studio.ui.labels import BOOK_STATUS, PAGE_STATUS, badge, local_time, plain
from kdp_studio.ui.launch import UiArgs
from kdp_studio.ui.market_copy import copy_box, copy_button, copy_progress, source_caption
from kdp_studio.ui.media import inline_images, thumbnail
from kdp_studio.ui.price_tab import price_tab
from kdp_studio.ui.published import published_header, published_result
from kdp_studio.ui.redo import FEATURES, PAGES, features_box, pages_box, select_box
from kdp_studio.ui.step_panel import finalize_tab, step_panel, step_runner
from kdp_studio.ui.wizard import OF_STEP, wizard, wizard_actions
from kdp_studio.validation import plural

BOOK_PARAM = "book"
BOOK_KEY = "book_choice"
TABS_KEY = "book_tabs"
CHARACTERS_KEY = "book_characters"  # UI-10: bohaterowie w nagłówku, tylko do odczytu
FINALIZE_TAB, PRICE_TAB = "Składanie", "Cena"
PAGES_TAB, APLUS_TAB = "Strony", "A+ Content"
FRONT_TAB, COVER_TAB = "Strony wstępne", "Okładka"
METADATA_TAB = "Metadane i opis"
PAGE_PX = 800  # z zapasem na widok pełnoekranowy miniatury
COVER_PX = 2000
LOG_EVENTS = 200
COVER_DOWNLOAD = "cover_tab_"  # przedrostek klucza przycisku pobrania na karcie „Okładka”
# Kreator (UI-6): karta, którą otwiera „Popraw” i „Powtórz” po kroku.
FIX_TABS: dict[WizardKey, str] = {
    "ideas": IDEAS_TAB,
    "images": IDEAS_TAB,
    "front-matter": METADATA_TAB,
    "finalize": FINALIZE_TAB,
    "cover": METADATA_TAB,
}
REPEAT_TABS: dict[WizardKey, str] = {**FIX_TABS, "images": PAGES_TAB}


def book_page(args: UiArgs, books: st.Page) -> None:
    """Strona książki; `books` to strona z listą, do której prowadzi link powrotu."""
    st.page_link(books, label="Wszystkie książki", icon=":material/arrow_back:")
    names = book_names(args.output_dir)
    name = _choose_book(args, names)
    if name is None:
        return
    path = args.output_dir / name
    if copy_progress(path, BOOK_PARAM):  # FR-29: ta sesja robi kopię tej książki
        return
    run = step_runner().run_of(path)
    # Przed odczytem stanu: gdy krok skończy się w trakcie rysowania, strona ma stary stan,
    # więc musi dalej pokazywać trwający krok, a odświeży ją dopiero panel kroku.
    running = run is not None and run.running
    try:
        state = book_state(path)
    except AppError as e:
        st.title(plain(name))
        for line in e.errors:
            st.error(plain(line))
        return
    _header(state, running)
    busy = state.busy or running
    wizard(state, run, running, busy)  # UI-6: kroki książki i ramka następnego
    if run is not None:
        actions = None
        if run.step in OF_STEP:
            actions = wizard_actions(state, TABS_KEY, FIX_TABS, REPEAT_TABS)
        step_panel(run, running, actions)
    views: dict[str, Callable[[BookState], None]] = {
        PAGES_TAB: lambda state: _pages(state, busy),
        IDEAS_TAB: lambda state: ideas_tab(state, busy),
        FRONT_TAB: lambda state: _front_pages(state, busy),
        COVER_TAB: lambda state: _cover(state, busy),
        METADATA_TAB: lambda state: _metadata(state, busy),
        APLUS_TAB: lambda state: _aplus(state, busy),
        "Canva": _canva,
        FINALIZE_TAB: lambda state: finalize_tab(state, busy),
        PRICE_TAB: price_tab,
        "Log": _log,
    }
    # `on_change="rerun"`: liczy się tylko otwarta karta, więc okładka i A+ nie spowalniają galerii.
    tabs = st.tabs(list(views), key=TABS_KEY, on_change="rerun")
    for tab, view in zip(tabs, views.values(), strict=True):
        if tab.open:
            with tab:
                view(state)


def _choose_book(args: UiArgs, names: list[str]) -> str | None:
    """Nazwa książki z adresu strony; lista w panelu bocznym zmienia adres."""
    asked = st.query_params.get(BOOK_PARAM)
    name = asked if asked in names else None
    st.session_state[BOOK_KEY] = name

    def changed() -> None:
        chosen = st.session_state[BOOK_KEY]
        if chosen is None:
            st.query_params.pop(BOOK_PARAM, None)
        else:
            st.query_params[BOOK_PARAM] = chosen

    with st.sidebar:
        st.selectbox(
            "Książka",
            names,
            index=None,
            key=BOOK_KEY,
            on_change=changed,
            placeholder="Wybierz książkę",
        )
        st.caption(plain(str(args.output_dir)))
    if name is not None:
        return name
    if asked is not None:
        st.error(plain(f"W katalogu {args.output_dir} nie ma książki „{asked}”."))
    if names:
        st.info("Wybierz książkę z listy po lewej.")
    else:
        no_books(args)
    return None


def no_books(args: UiArgs) -> None:
    st.info(
        plain(f"W katalogu {args.output_dir} nie ma książek. ")
        + "Nową zaczniesz przyciskiem „Nowa książka”."
    )


def _header(state: BookState, running: bool) -> None:
    manifest = state.manifest
    st.title(plain(manifest.input.theme if state.ideas is None else state.ideas.book.title))
    theme = plain(f"{state.path.name} · temat: {manifest.input.theme}")
    st.markdown(f"{badge(BOOK_STATUS[manifest.status])} {theme}")
    source_caption(state)  # FR-29
    _characters(state)  # FR-27, UI-10
    if state.busy and not running:
        st.info(
            "Na tej książce pracuje teraz inne uruchomienie KDP Studio. Odśwież stronę później. "
            + plain(f"Jeśli żadne nie działa, usuń plik {LOCK_FILE} z katalogu książki.")
        )
    limit = current_limit(state)
    metrics = {
        "Gotowe strony": f"{len(manifest.ok_pages)} / {len(manifest.pages)}",
        "Strony książki": str(manifest.layout.pages_in_book),
        "Rynek": manifest.input.market,
        "Koszt": format_usd(manifest.cost_usd),
        LIMIT_LABEL: "?" if limit is None else format_usd(limit),
    }
    for column, (label, value) in zip(st.columns(len(metrics)), metrics.items(), strict=True):
        column.metric(label, value)
    with st.container(horizontal=True, vertical_alignment="center"):
        with st.popover(
            "Zmień limit kosztu", icon=":material/savings:", key=LIMIT_KEY, disabled=running
        ):
            limit_editor(state, state.busy or running)
        published_header(state, state.busy or running)  # FR-28 (UI-8)
        copy_button(state, state.busy or running)  # FR-29
    # #156: gotowe pliki do KDP, zawsze pod ręką
    download_buttons(kdp_files(state.path, state.manifest, running=running))
    published_result(state)
    copy_box(state, state.busy or running)
    for line in state.ideas_errors:
        st.error(plain(line))
    if state.warnings:
        with st.expander(f"Błędy i ostrzeżenia: {len(state.warnings)}", expanded=True):
            st.markdown("\n".join(f"- {plain(line)}" for line in state.warnings))


def _characters(state: BookState) -> None:
    """Bohaterowie książki tylko do odczytu: po utworzeniu książki się ich nie zmienia,
    jak w `ideas --redo` (FR-27)."""
    characters = state.manifest.input.characters or []
    if not characters:
        return
    with st.container(key=CHARACTERS_KEY), st.expander(f"Bohaterowie ({len(characters)})"):
        for cast_id, character in zip(cast_ids(characters), characters, strict=True):
            line = f"**{plain(cast_id)}**: {plain(character.look)}"
            if character.personality:
                line += f" · {plain(character.personality)}"
            st.markdown(line)
        st.caption(
            "Wygląd trafia do promptów grafik, imię i charakter tylko do tekstów. Bohaterów "
            "książki już nie zmienisz: nową obsadę daje nowa książka."
        )


# --- Obrazy ----------------------------------------------------------------------------------


@st.cache_data(show_spinner=False, max_entries=500)
def _cached_thumbnail(path: str, mtime_ns: int, max_px: int) -> bytes:
    return thumbnail(Path(path), max_px)


def _image(path: Path, max_px: int, caption: str | None = None) -> None:
    """Miniatura; plik uszkodzony albo usunięty w trakcie kroku to komunikat w jego miejscu."""
    try:
        data = _cached_thumbnail(str(path), path.stat().st_mtime_ns, max_px)
    except (OSError, SyntaxError, ValueError) as e:  # SyntaxError: Pillow przy złym PNG
        st.error(plain(f"nie można odczytać {path.name}: {e}"))
        return
    st.image(data, caption=caption, width="stretch")


# --- Strony ----------------------------------------------------------------------------------


def _qa_text(qa: QAResult | None) -> str:
    if qa is None:
        return "bez QA"
    return "QA: przeszła" if qa.passed else f"QA: odrzucona ({qa.summary()})"


def _card(
    info: ManifestPage | FrontPage | CopyrightPage,
    raw: Path | None,
    final: Path | None,
    lines: Sequence[str],
) -> None:
    """Jedna strona w galerii: grafika, stan, próby, QA i błąd."""
    image = final or raw
    if image is not None:
        _image(image, PAGE_PX)
    badges = [badge(PAGE_STATUS[info.status])]
    if info.status == "ok" and final is None:
        badges.append(badge(("red", f"brak pliku {info.name}.png")))
    if not isinstance(info, CopyrightPage) and info.action == "regenerate":
        badges.append(badge(("orange", "do ponownego wygenerowania")))
    if isinstance(info, ManifestPage) and info.edited_by_user:
        badges.append(badge(("violet", "podmieniona ręcznie")))
    st.markdown(f"**{plain(info.name)}** {' '.join(badges)}")
    for line in lines:
        st.markdown(plain(line))
    if not isinstance(info, CopyrightPage):  # prawa autorskie składa program, bez modelu
        attempts = plural(info.attempts, "próba", "próby", "prób")
        st.caption(plain(f"{attempts} · {_qa_text(info.qa)}"))
    if info.error is not None:
        st.error(plain(info.error))


def _idea_lines(page: PageState, ideas: BookIdeas | None) -> list[str]:
    if page.idea is not None:
        return [f"{page.idea.id}: {page.idea.title}", page.idea.scene]
    missing = "" if ideas is None else " (nie ma go w ideas.json)"
    return [f"{page.info.idea_id}{missing}"]


def _pages(state: BookState, busy: bool) -> None:
    add_pages_box(state, busy)  # UI-11: nowe strony na końcu książki (FR-32)
    pages_box(state, busy)  # UI-4: zaznaczone strony, plan i koszt, potwierdzenie
    grid = st.grid(min_column_width=260, border=True)
    for page in state.pages:
        with grid.cell():
            _card(page.info, page.raw, page.final, _idea_lines(page, state.ideas))
            _rejected(page.info.name, page.rejected, "Próby odrzucone przez QA")
            select_box(PAGES, page.info.name, busy)


def _rejected(name: str, paths: list[Path], label: str) -> None:
    """Odrzucone próby obok obecnej grafiki; miniatury dopiero po rozwinięciu."""
    if not paths:
        return
    box = st.expander(f"{label}: {len(paths)}", key=f"rejected_{name}", on_change="rerun")
    if box.open:
        with box:
            for path in paths:
                _image(path, PAGE_PX, plain(path.name))


def _front_pages(state: BookState, busy: bool) -> None:
    front_boxes(state, busy)  # UI-7: warianty, plan i koszt, potwierdzenie
    if not state.front:
        st.info("Książka nie ma jeszcze stron wstępnych.")
        return
    grid = st.grid(min_column_width=260, border=True)
    for page in state.front:
        with grid.cell():
            _card(page.info, page.raw, page.final, [])


# --- Okładka, metadane, A+, Canva i log ------------------------------------------------------


def _cover(state: BookState, busy: bool) -> None:
    cover_box(COVER, state, "**Nowa okładka**", busy)  # UI-7: opcje, plan i koszt
    cover_summary(state)
    if state.manifest.cover is not None:  # #156
        ready = kdp_files(state.path, state.manifest, running=busy)
        download_buttons(ready, COVER_DOWNLOAD, ("cover",))
    cover_details(state)  # UI-7a: miniaturka, szerokość i kolory tytułu, paleta
    files = None if state.manifest.cover is None else state.manifest.cover.files
    if files is None:
        st.info(
            "Książka nie ma jeszcze okładki. Zrób ją w ramce wyżej, w kreatorze albo "
            "poleceniem kdp-studio cover."
        )
        return
    images = {
        files.png: "Okładka",
        files.proof: "Symulacja druku",
        files.preview: "Linie cięcia, strefy i pole kodu",
        files.gamut: "Zmiany kolorów w druku",
    }
    grid = st.grid(2)
    for relative, label in images.items():
        with grid.cell():
            path = state.file(relative)
            if path is None:
                st.warning(plain(f"{label}: brak pliku {relative}"))
            else:
                _image(path, COVER_PX, plain(f"{label} ({relative})"))


def _copyable(label: str, text: str, language: str | None = None) -> None:
    """Tekst w ramce z przyciskiem kopiowania."""
    st.markdown(f"**{plain(label)}**")
    st.code(text, language=language, wrap_lines=True)


def _read(path: Path) -> str:
    """Tekst pliku, który użytkownik mógł zapisać w innym kodowaniu."""
    return path.read_text(encoding="utf-8", errors="replace")


def _metadata(state: BookState, busy: bool) -> None:
    metadata_editor(state, busy)  # UI-5
    if state.ideas is not None:
        book = state.ideas.book
        _copyable("Tytuł", book.title)
        _copyable("Podtytuł", book.subtitle)
        st.markdown("**Słowa kluczowe**")
        with st.grid(min_column_width=260):
            for keyword in book.keywords:
                st.code(keyword, language=None, wrap_lines=True)
    path = state.file(DESCRIPTION_FILE)
    if path is not None:
        text = _read(path).strip()
        count = f"{len(text)} / {KDP_DESCRIPTION_MAX_CHARS} znaków ze znacznikami HTML"
        _copyable(f"Opis do wklejenia w KDP ({DESCRIPTION_FILE}, {count})", text, "html")
        with st.container(border=True):
            st.html(text)  # Streamlit usuwa skrypty
    elif state.ideas is not None:
        text = state.ideas.book.description
        _copyable(f"Opis ({len(text)} znaków, bez {DESCRIPTION_FILE})", text)


def _aplus(state: BookState, busy: bool) -> None:
    aplus_box(state, busy)  # UI-7: opcje, plan i koszt, potwierdzenie
    texts = read_aplus_texts(state.path, state.manifest)
    texts_editor(state, texts, busy)
    if state.features:
        st.subheader("Grafiki kolumn z modelu")
        features_box(state, busy)  # UI-4
        grid = st.grid(min_column_width=260, border=True)
        for feature in state.features:
            with grid.cell():
                _feature(feature, busy)
    path = state.file(PREVIEW_FILE)
    if path is None and state.manifest.aplus is None:
        st.info(
            "Książka nie ma jeszcze A+ Content. Zrób je w ramce wyżej albo poleceniem "
            "kdp-studio aplus."
        )
        return
    if state.manifest.aplus is not None:
        aplus_downloads(aplus_files(state.path, state.manifest, running=busy))
    preview(state, texts, None if path is None else inline_images(_read(path), state.path))


def _feature(feature: FeatureState, busy: bool) -> None:
    info = feature.info
    if feature.raw is not None:
        _image(feature.raw, PAGE_PX)
    else:
        st.warning(plain(f"brak pliku {info.raw}"))
    st.markdown(f"**Kolumna {info.column}**: " + plain(f"{info.theme}, strona {info.page}"))
    qa = (
        "bez kontroli"
        if info.qa is None
        else "kontrola: przeszła"
        if info.qa.passed
        else (f"kontrola: odrzucona ({info.qa.summary()})")
    )
    attempts = plural(info.attempts, "próba", "próby", "prób")
    st.caption(plain(f"{attempts} · {qa} · {info.model}, jakość {info.quality}"))
    column = str(info.column)
    _rejected(f"feature_{column}", feature.rejected, "Wcześniejsze i odrzucone grafiki")
    select_box(FEATURES, column, busy)


def _canva(state: BookState) -> None:
    path = state.file(CANVA_FILE)
    if path is None:
        st.info(f"Nie ma jeszcze pliku {CANVA_FILE}. Powstaje przy składaniu książki.")
        return
    st.markdown(_read(path))


def _log_row(event: LogEvent) -> dict[str, str]:
    return {
        "Czas": local_time(event.time),
        "Poziom": event.level,
        "Zdarzenie": event.event,
        "Szczegóły": ", ".join(f"{key}: {value}" for key, value in event.fields.items()),
    }


def _log(state: BookState) -> None:
    events = recent_events(state.path, LOG_EVENTS)
    if not events:
        st.info("Log książki jest pusty.")
        return
    st.caption(f"Ostatnie zdarzenia, od najnowszego (najwyżej {LOG_EVENTS}).")
    st.dataframe([_log_row(event) for event in events], hide_index=True)
