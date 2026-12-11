"""Poprawki pomysłów i opisu (FR-25, UI-5): tabela `ideas.json`, metadane, nowe pomysły.

Tabela i formularz metadanych zapisują `ideas.json` tak jak ręczna edycja (zasada 2 z
`docs/ui.md`): usługa `save_ideas()` w procesie strony, tym samym modelem Pydantic co CLI,
atomowo i pod blokadą książki, z kontrolą przypisania stron i chronionych nazw. Nowe pomysły
od modelu (`ideas --redo`) to płatny krok: plan z kosztem i potwierdzenie jak w UI-4.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import streamlit as st

from kdp_studio.book_input import BookInput
from kdp_studio.models import BookIdeas, PageIdea
from kdp_studio.pipeline.book import assigned_manifest
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.ideas import (
    RedoIdeasRequest,
    SaveIdeasRequest,
    redo_ideas_plan,
    save_ideas,
)
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import plain
from kdp_studio.ui.redo import RedoKind, box

IDEAS_TAB = "Pomysły"
IDEAS = RedoKind(
    "redo_ideas",
    "ideas",
    "redo_idea",
    ("pomysł", "pomysły", "pomysłów"),
    title="Nowe pomysły od modelu",
    retries="z kolejnymi rundami po odrzuceniu przez weryfikację",
    purpose="do wymiany",
)
REDO_SELECT_KEY = IDEAS.key("select")
REDO_REVIEW_KEY = IDEAS.key("review")
# Tabele: pomysły stron z grafiką (scena tylko do odczytu) i reszta (strony bez grafiki, zapas).
LOCKED_TABLE, FREE_TABLE = "ideas_locked", "ideas_free"
SAVE_KEY = "ideas_save"
METADATA_EDIT = "metadata_edit"
METADATA_FORM = "metadata_form"
METADATA_SAVE = "meta_save"
META_KEYS = {
    "title": "meta_title",
    "subtitle": "meta_subtitle",
    "keywords": "meta_keywords",
    "headline": "meta_headline",
    "about": "meta_about",
    "benefits": "meta_benefits",
    "closing": "meta_closing",
}
_FOR = "ideas_edit_for"  # książka i suma ideas.json, z których są poprawki w tabelach i formularzu
_RESULT = "ideas_save_result"
SAVED = "Zapisano"
NOT_SAVED = "Nie zapisano: popraw i zapisz jeszcze raz"
RESERVE = "zapas"
LIST_COLUMNS = ("elements", "cast")
TEXT_COLUMNS = ("subject", "action", "setting")


@dataclass
class SaveNotes:
    """Port `Progress` zapisu: komunikaty usługi pokazane przy tabeli albo formularzu."""

    infos: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def step_started(self, step: str) -> None:
        pass

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        pass

    @contextmanager
    def track(self, label: str, total: int) -> Iterator[Callable[[], None]]:
        yield lambda: None

    def info(self, message: str) -> None:
        self.infos.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)


@dataclass(frozen=True)
class SaveResult:
    """Wynik ostatniego zapisu: gdzie go pokazać i co powiedzieć."""

    book: str
    where: str  # SAVE_KEY albo METADATA_SAVE
    errors: list[str]
    notes: SaveNotes


# --- Wiersze tabeli ----------------------------------------------------------------------------


def page_names(state: BookState, ideas: BookIdeas) -> dict[str, str]:
    """Id pomysłu → strona, jak przypisze je krok grafik (przed pierwszą grafiką kolejność)."""
    return {page.idea_id: page.name for page in assigned_manifest(state.manifest, ideas).pages}


def locked_ideas(state: BookState, ideas: BookIdeas) -> set[str]:
    """Pomysły stron, które mają już grafikę: zmiana sceny to nowa, płatna grafika."""
    pages = assigned_manifest(state.manifest, ideas).pages
    return {page.idea_id for page in pages if page.raw_sha256 is not None}


def idea_row(idea: PageIdea, page: str | None, cast: bool) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": idea.id,
        "page": page or RESERVE,
        "title": idea.title,
        "scene": idea.scene,
        "elements": ", ".join(idea.elements),
        "subject": idea.subject or "",
        "characters": idea.characters,
        "action": idea.action or "",
        "setting": idea.setting or "",
        "source": "Twoja scena" if idea.source == "user" else "model",
    }
    if cast:
        row["cast"] = ", ".join(idea.cast or [])
    return row


def apply_edits(idea: dict[str, Any], edits: dict[str, Any]) -> dict[str, Any]:
    """Pomysł z `ideas.json` (dane JSON) z poprawkami jednego wiersza tabeli."""
    result = dict(idea)
    for column, value in edits.items():
        if column in LIST_COLUMNS:
            items = [item.strip() for item in str(value or "").split(",") if item.strip()]
            result[column] = items if items or column == "elements" else None
        elif column in TEXT_COLUMNS:
            result[column] = (str(value).strip() or None) if value is not None else None
        elif column == "characters":
            result[column] = None if value is None else int(value)
        elif column in ("title", "scene"):
            result[column] = "" if value is None else str(value)
    return result


def edited_ideas(ideas: BookIdeas, tables: dict[str, list[str]]) -> dict[str, Any]:
    """Treść `ideas.json` z poprawkami z tabel. `tables`: klucz tabeli → id w jej wierszach."""
    data = ideas.model_dump(mode="json")
    by_id = {idea["id"]: n for n, idea in enumerate(data["pages"])}
    for key, ids in tables.items():
        state = st.session_state.get(key)
        rows = state.get("edited_rows", {}) if isinstance(state, dict) else {}
        for row, edits in rows.items():
            n = by_id[ids[int(row)]]
            data["pages"][n] = apply_edits(data["pages"][n], edits)
    return data


# --- Karta „Pomysły” -----------------------------------------------------------------------------


def ideas_tab(state: BookState, busy: bool) -> None:
    ideas = state.ideas
    if ideas is None:
        st.info(
            plain(
                "Pomysłów nie da się odczytać (błąd na górze strony). Popraw ideas.json "
                "w edytorze i odśwież stronę."
            )
        )
        return
    _reset_when_file_changed(state)
    pages = page_names(state, ideas)
    st.subheader("Nowe pomysły od modelu")
    _redo_box(state, ideas, pages, busy)
    st.subheader("Popraw pomysły")
    _editor(state, ideas, pages, busy)


def _reset_when_file_changed(state: BookState) -> None:
    """Poprawki w tabelach i formularzu dotyczą pliku, który był na ekranie. Gdy plik się
    zmienił (zapis, krok, edytor), stare poprawki znikają, a pola biorą nową treść."""
    shown = (str(state.path), state.ideas_sha256)
    if st.session_state.get(_FOR) == shown:
        return
    for key in (LOCKED_TABLE, FREE_TABLE, *META_KEYS.values()):
        st.session_state.pop(key, None)
    st.session_state[_FOR] = shown


def _redo_box(state: BookState, ideas: BookIdeas, pages: dict[str, str], busy: bool) -> None:
    """Wymiana wybranych pomysłów na nowe od modelu (`ideas --redo`), po planie i koszcie."""
    options = [idea.id for idea in ideas.pages if idea.source == "model"]
    titles = {idea.id: idea.title for idea in ideas.pages}
    st.multiselect(
        "Pomysły do wymiany",
        options,
        key=REDO_SELECT_KEY,
        format_func=lambda i: f"{i} · {pages.get(i, RESERVE)} · {titles[i]}",
        placeholder="Wybierz pomysły",
        disabled=busy,
        help="Model wymyśli nowe pomysły z tymi samymi id. Twoich scen (--scenes) nie "
        "wymienia: popraw je w tabeli niżej.",
    )
    chosen = [i for i in st.session_state.get(REDO_SELECT_KEY, []) if i in options]

    def review_option(config: Any) -> tuple[Any, ...]:
        st.session_state.setdefault(REDO_REVIEW_KEY, state.manifest.input.review_ideas)
        st.toggle("Weryfikacja nowych pomysłów", key=REDO_REVIEW_KEY, disabled=busy)
        return (bool(st.session_state[REDO_REVIEW_KEY]),)

    def request(values: tuple[Any, ...]) -> RedoIdeasRequest:
        (review,) = values
        return RedoIdeasRequest(book=state.path, ids=chosen, values=BookInput(review_ideas=review))

    def clear() -> None:
        st.session_state[REDO_SELECT_KEY] = []

    box(
        IDEAS,
        state,
        chosen,
        busy,
        options=review_option,
        request=request,
        plan=redo_ideas_plan,
        help_text="Stare pomysły zostają w ideas.json w śladzie weryfikacji. Strona, która ma "
        "już grafikę, zachowuje ją do kroku grafik, który narysuje nową (osobny koszt).",
        clear=clear,
        confirm="wymień",
    )


def _editor(state: BookState, ideas: BookIdeas, pages: dict[str, str], busy: bool) -> None:
    cast = bool(state.manifest.input.characters)
    locked = locked_ideas(state, ideas)
    rows = {
        LOCKED_TABLE: [i for i in ideas.pages if i.id in locked],
        FREE_TABLE: [i for i in ideas.pages if i.id not in locked],
    }
    st.caption(
        "Tytuł, przedmioty i tagi sceny nie trafiają do promptu grafiki, więc ich poprawka nic "
        "nie kosztuje. Scena opisuje grafikę: na stronach z grafiką jest tylko do odczytu, "
        "a nową dają „Nowe pomysły od modelu” i krok grafik."
    )
    labels = {
        LOCKED_TABLE: "Strony z grafiką",
        FREE_TABLE: "Strony bez grafiki i zapas dla QA",
    }
    for key, items in rows.items():
        if not items:
            continue
        st.markdown(f"**{labels[key]}** ({len(items)})")
        locked_columns = ["id", "page", "source"] + (["scene"] if key == LOCKED_TABLE else [])
        st.data_editor(
            [idea_row(idea, pages.get(idea.id), cast) for idea in items],
            key=key,
            num_rows="fixed",
            hide_index=True,
            disabled=True if busy else locked_columns,
            column_config=_columns(cast),
            column_order=list(_columns(cast)),
            alt=f"Pomysły: {labels[key]}",
        )
    tables = {key: [idea.id for idea in items] for key, items in rows.items() if items}

    # Po udanym zapisie plik ma nową sumę, więc poprawki w tabelach znikają same.
    st.button(
        "Zapisz pomysły",
        key=SAVE_KEY,
        type="primary",
        icon=":material/save:",
        on_click=_save,
        args=(state, SAVE_KEY, lambda: edited_ideas(ideas, tables)),
        disabled=busy or not _has_edits(tables),
    )
    _show_result(state, SAVE_KEY)
    if busy:
        st.caption("Książka jest zajęta: poczekaj na koniec trwającego kroku.")


def _has_edits(tables: dict[str, list[str]]) -> bool:
    for key in tables:
        state = st.session_state.get(key)
        if isinstance(state, dict) and state.get("edited_rows"):
            return True
    return False


def _columns(cast: bool) -> dict[str, Any]:
    columns: dict[str, Any] = {
        "page": st.column_config.TextColumn("Strona", width="small"),
        "id": st.column_config.TextColumn("Id", width="small"),
        "title": st.column_config.TextColumn("Tytuł", required=True),
        "scene": st.column_config.TextColumn(
            "Scena", width="large", required=True, help="Po angielsku, trafia do promptu grafiki"
        ),
        "elements": st.column_config.TextColumn("Przedmioty", help="Po przecinku, po angielsku"),
        "subject": st.column_config.TextColumn("Postać", help="Rodzaj głównej postaci"),
        "characters": st.column_config.NumberColumn(
            "Liczba postaci", min_value=0, step=1, format="%d"
        ),
        "action": st.column_config.TextColumn("Czynność"),
        "setting": st.column_config.TextColumn("Miejsce"),
    }
    if cast:
        columns["cast"] = st.column_config.TextColumn(
            "Bohaterowie", help="Imiona bohaterów w scenie, po przecinku"
        )
    columns["source"] = st.column_config.TextColumn("Źródło", width="small")
    return columns


# --- Metadane i opis ----------------------------------------------------------------------------


def metadata_editor(state: BookState, busy: bool) -> None:
    """Formularz metadanych i części opisu KDP nad ich podglądem w karcie „Metadane i opis”."""
    ideas = state.ideas
    if ideas is None:
        return
    _reset_when_file_changed(state)
    book = ideas.book
    initial = {
        "title": book.title,
        "subtitle": book.subtitle,
        "keywords": "\n".join(book.keywords),
        "headline": book.headline or "",
        "about": book.about if book.about is not None else book.description,
        "benefits": "\n".join(book.benefits),
        "closing": book.closing or "",
    }
    for name, key in META_KEYS.items():
        st.session_state.setdefault(key, initial[name])
    edit = st.expander("Popraw metadane i opis", key=METADATA_EDIT, on_change="rerun")
    if not edit.open:
        return
    with edit:
        published = state.manifest.published
        locked = busy or published is not None  # FR-28: KDP nie zmieni tytułu ani podtytułu
        if published is not None:
            st.info(
                plain(
                    f"Książka jest w sprzedaży (ASIN {published.asin}): tytułu i podtytułu nie "
                    "zmienisz, bo KDP ich nie zmieni; inny tytuł to nowa książka. Słowa "
                    "kluczowe i opis możesz poprawiać."
                )
            )
        with st.form(METADATA_FORM, border=False):
            st.text_input("Tytuł", key=META_KEYS["title"], disabled=locked)
            st.text_input("Podtytuł", key=META_KEYS["subtitle"], disabled=locked)
            st.text_area(
                "Słowa kluczowe, po jednym w wierszu (najwyżej 7)",
                key=META_KEYS["keywords"],
                disabled=busy,
            )
            st.caption(
                "Części opisu KDP mogą mieć znaczniki <b>, <i> i <u>. Listę faktów o książce "
                "program dopisuje sam."
            )
            st.text_input("Hasło (nagłówek opisu)", key=META_KEYS["headline"], disabled=busy)
            st.text_area("Akapit o książce", key=META_KEYS["about"], disabled=busy)
            st.text_area("Korzyści, po jednej w wierszu", key=META_KEYS["benefits"], disabled=busy)
            st.text_input("Zdanie na koniec", key=META_KEYS["closing"], disabled=busy)
            st.form_submit_button(
                "Zapisz metadane",
                key=METADATA_SAVE,
                type="primary",
                icon=":material/save:",
                on_click=_save,
                args=(state, METADATA_SAVE, lambda: _edited_metadata(ideas)),
                disabled=busy,
            )
        _show_result(state, METADATA_SAVE)


def _lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def _edited_metadata(ideas: BookIdeas) -> dict[str, Any]:
    values = {name: str(st.session_state.get(key, "")) for name, key in META_KEYS.items()}
    data = ideas.model_dump(mode="json")
    data["book"].update(
        title=values["title"],
        subtitle=values["subtitle"],
        keywords=_lines(values["keywords"]),
        headline=values["headline"].strip() or None,
        about=values["about"],
        benefits=_lines(values["benefits"]),
        closing=values["closing"].strip() or None,
    )
    return data


# --- Zapis -----------------------------------------------------------------------------------


def _save(state: BookState, where: str, data: Callable[[], dict[str, Any]]) -> None:
    """Zapis w procesie strony; wynik pokazuje następne odświeżenie przy przycisku `where`."""
    notes = SaveNotes()
    try:
        request = SaveIdeasRequest(
            book=state.path, ideas=data(), expected_sha256=state.ideas_sha256
        )
        save_ideas(read_config(), request, notes)
    except AppError as e:
        st.session_state[_RESULT] = SaveResult(str(state.path), where, e.errors, notes)
        return
    st.session_state[_RESULT] = SaveResult(str(state.path), where, [], notes)


def _show_result(state: BookState, where: str) -> None:
    result = st.session_state.get(_RESULT)
    if not isinstance(result, SaveResult) or (result.book, result.where) != (
        str(state.path),
        where,
    ):
        return
    with st.container(key=f"{where}_result"):
        if result.errors:
            st.error(
                "\n".join(f"- {plain(line)}" for line in result.errors),
                title=NOT_SAVED,
            )
            return
        st.success("\n".join(f"- {plain(line)}" for line in result.notes.infos), title=SAVED)
        if result.notes.warnings:
            st.warning("\n".join(f"- {plain(line)}" for line in result.notes.warnings))
