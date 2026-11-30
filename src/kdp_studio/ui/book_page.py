"""Podgląd jednej książki (FR-25, UI-2): tylko odczyt, bez wywołań API.

Książkę wskazuje parametr adresu `?book=<katalog>`. Musi to być nazwa z listy książek w
`UiArgs.output_dir`: link z innej strony nie może otworzyć dowolnego katalogu na dysku,
bo podgląd A+ uruchamia skrypt z pliku HTML książki.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

import streamlit as st

from kdp_studio.models import BookIdeas
from kdp_studio.pipeline.aplus_preview import PREVIEW_FILE
from kdp_studio.pipeline.canva import CANVA_FILE
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.listing import DESCRIPTION_FILE, KDP_DESCRIPTION_MAX_CHARS
from kdp_studio.pipeline.manifest import (
    BookStatus,
    CopyrightPage,
    FrontPage,
    ManifestPage,
    PageStatus,
)
from kdp_studio.pipeline.qa import QAResult
from kdp_studio.services.errors import AppError
from kdp_studio.services.state import (
    BookState,
    LogEvent,
    PageState,
    book_names,
    book_state,
    recent_events,
)
from kdp_studio.ui.launch import UiArgs
from kdp_studio.ui.media import inline_images, thumbnail
from kdp_studio.validation import plural

BOOK_PARAM = "book"
BOOK_KEY = "book_choice"
TABS_KEY = "book_tabs"
PAGE_PX = 800  # z zapasem na widok pełnoekranowy miniatury
COVER_PX = 2000
LOG_EVENTS = 200

BOOK_STATUS: dict[BookStatus, str] = {
    "ideas_ready": ":blue-badge[pomysły gotowe]",
    "raw_ready": ":blue-badge[grafiki gotowe]",
    "completed": ":green-badge[ukończona]",
    "partial": ":orange-badge[niekompletna]",
    "failed": ":red-badge[błąd]",
    "budget_exceeded": ":red-badge[przekroczony limit kosztu]",
    "running": ":gray-badge[w trakcie]",  # tylko manifesty sprzed FR-17
}
PAGE_STATUS: dict[PageStatus, str] = {
    "pending": ":gray-badge[brak grafiki]",
    "raw_ok": ":blue-badge[przed obróbką]",
    "ok": ":green-badge[gotowa]",
    "failed": ":red-badge[błąd]",
}


def plain(text: str) -> str:
    """Tekst bez znaczenia w Markdownie: tytuły i błędy mogą mieć `$`, `*`, `_` albo `:`."""
    return re.sub(r"([!-/:-@\[-`{-~])", r"\\\1", text)


def book_page(args: UiArgs) -> None:
    names = book_names(args.output_dir)
    name = _choose_book(args, names)
    if name is None:
        return
    try:
        state = book_state(args.output_dir / name)
    except AppError as e:
        st.title(plain(name))
        for line in e.errors:
            st.error(plain(line))
        return
    _header(state)
    views: dict[str, Callable[[BookState], None]] = {
        "Strony": _pages,
        "Strony wstępne": _front_pages,
        "Okładka": _cover,
        "Metadane i opis": _metadata,
        "A+ Content": _aplus,
        "Canva": _canva,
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
    if BOOK_KEY not in st.session_state and args.book is not None:  # początek sesji
        st.query_params.setdefault(BOOK_PARAM, args.book)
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
        st.info(
            plain(f"W katalogu {args.output_dir} nie ma książek. Nową zaczyna kdp-studio ideas.")
        )
    return None


def _header(state: BookState) -> None:
    manifest = state.manifest
    st.title(plain(manifest.input.theme if state.ideas is None else state.ideas.book.title))
    theme = plain(f"{state.path.name} · temat: {manifest.input.theme}")
    st.markdown(f"{BOOK_STATUS[manifest.status]} {theme}")
    if state.busy:
        st.info(
            "Na tej książce pracuje teraz inne uruchomienie KDP Studio. Odśwież stronę później."
        )
    metrics = {
        "Gotowe strony": f"{len(manifest.ok_pages)} / {len(manifest.pages)}",
        "Strony książki": str(manifest.layout.pages_in_book),
        "Rynek": manifest.input.market,
        "Koszt": format_usd(manifest.cost_usd),
    }
    for column, (label, value) in zip(st.columns(len(metrics)), metrics.items(), strict=True):
        column.metric(label, value)
    for line in state.ideas_errors:
        st.error(plain(line))
    if state.warnings:
        with st.expander(f"Błędy i ostrzeżenia: {len(state.warnings)}", expanded=True):
            st.markdown("\n".join(f"- {plain(line)}" for line in state.warnings))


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
    badges = [PAGE_STATUS[info.status]]
    if info.status == "ok" and final is None:
        badges.append(f":red-badge[{plain(f'brak pliku {info.name}.png')}]")
    if not isinstance(info, CopyrightPage) and info.action == "regenerate":
        badges.append(":orange-badge[do ponownego wygenerowania]")
    if isinstance(info, ManifestPage) and info.edited_by_user:
        badges.append(":violet-badge[podmieniona ręcznie]")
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


def _pages(state: BookState) -> None:
    grid = st.grid(min_column_width=260, border=True)
    for page in state.pages:
        with grid.cell():
            _card(page.info, page.raw, page.final, _idea_lines(page, state.ideas))


def _front_pages(state: BookState) -> None:
    if not state.front:
        st.info("Książka nie ma jeszcze stron wstępnych.")
        return
    grid = st.grid(min_column_width=260, border=True)
    for page in state.front:
        with grid.cell():
            _card(page.info, page.raw, page.final, [])


# --- Okładka, metadane, A+, Canva i log ------------------------------------------------------


def _cover(state: BookState) -> None:
    files = None if state.manifest.cover is None else state.manifest.cover.files
    if files is None:
        st.info("Książka nie ma jeszcze okładki. Robi ją polecenie kdp-studio cover.")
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


def _metadata(state: BookState) -> None:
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


def _aplus(state: BookState) -> None:
    path = state.file(PREVIEW_FILE)
    if path is None:
        st.info("Książka nie ma jeszcze A+ Content. Robi je polecenie kdp-studio aplus.")
        return
    # Ramka uruchamia skrypt przycisków kopiowania. Plik składa program, a teksty od modelu
    # są w nim zakodowane (`aplus_preview`).
    st.iframe(inline_images(_read(path), state.path), height=1000)


def _canva(state: BookState) -> None:
    path = state.file(CANVA_FILE)
    if path is None:
        st.info(f"Nie ma jeszcze pliku {CANVA_FILE}. Robi go polecenie kdp-studio finalize.")
        return
    st.markdown(_read(path))


def _local_time(time: str) -> str:
    try:
        return datetime.fromisoformat(time).astimezone().strftime("%d.%m.%Y %H:%M:%S")
    except ValueError:
        return time


def _log_row(event: LogEvent) -> dict[str, str]:
    return {
        "Czas": _local_time(event.time),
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
