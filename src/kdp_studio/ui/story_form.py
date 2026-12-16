"""Bohaterowie (FR-27) i własne sceny (FR-26) w formularzu nowej książki (FR-25, UI-10).

Pola trzyma stan sesji, a wartości do kontroli i pliku parametrów składają funkcje tego
modułu, także w wywołaniach zwrotnych przycisków, czyli przed narysowaniem pól. Walidacja
to te same funkcje co w CLI (`parse_characters()`, `parse_scenes()`), więc błędy zaczynają
się od `--character:` albo `--scenes:` i strona pokazuje je pod sekcją, której dotyczą.

Biblioteka bohaterów do serii to katalog `postacie/` obok katalogu książek. Jej pliki mają
nagłówki `# Look`, `# Name` i `# Personality`, jak plik `--character @plik`, i użytkownik
może je poprawiać w edytorze (zasada 2 z docs/ui.md).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd
import streamlit as st
from pydantic import ValidationError

from kdp_studio.book_input import (
    BookInputError,
    character_text,
    parse_character,
    parse_characters,
    parse_scenes,
    read_scenes,
)
from kdp_studio.models import MAX_CHARACTERS, Character, UserScene
from kdp_studio.pipeline.output import slugify, write_bytes_atomic
from kdp_studio.ui.labels import plain

LIBRARY_DIR = "postacie"  # obok katalogu książek, jak `ksiazki/` z UI-6
LIBRARY_TYPES = ("md", "txt", "yaml", "yml", "json")
PARTS = ("look", "name", "personality")

# Stałe klucze widżetów (NFR-14).
SECTION_KEY = "new_characters"
ADD_KEY = "new_character_add"
UPLOAD_KEY = "new_character_upload"
LIBRARY_KEY = "new_character_library"
SCENES_ON = "new_scenes_on"
SCENES_TABLE = "new_scenes"
SCENES_UPLOAD = "new_scenes_upload"
# Stan sesji bez widżetów.
_COUNT = "new_character_count"
_NOTES = "new_characters_notes"  # (rodzaj, tekst) po ostatniej akcji w sekcji bohaterów
_SCENES_DATA = "new_scenes_data"  # wiersze tabeli scen bez poprawek z bieżącej tabeli
_SCENES_NOTES = "new_scenes_notes"


def row_key(number: int, part: str) -> str:
    """Klucz pola albo przycisku w wierszu bohatera `number` (od 1)."""
    return f"new_character_{number}_{part}"


def library_dir(output_dir: Path) -> Path:
    return output_dir.parent / LIBRARY_DIR


@dataclass
class Story:
    """Bohaterowie i sceny z formularza: wartości do `BookInput`, błędy i surowe pola."""

    characters: list[Character] | None = None
    scenes: list[UserScene] | None = None
    errors: dict[str, list[str]] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)  # do odcisku formularza


def story() -> Story:
    """Bohaterowie i sceny z bieżącego stanu sesji, sprawdzone jak w CLI."""
    rows = character_rows()
    result = Story(raw={"characters": rows})
    if rows:
        # Pusty wiersz też jest bohaterem (bez wyglądu), żeby numer w błędzie był numerem wiersza.
        raw = [{k: v for k, v in row.items() if v} for row in rows]
        try:
            result.characters = parse_characters(raw, "--character", Path.cwd())
        except BookInputError as e:
            result.errors["characters"] = e.errors
    if st.session_state.get(SCENES_ON):
        scenes = scene_input(scene_rows())
        result.raw["scenes"] = scenes
        try:
            result.scenes = parse_scenes(scenes, "--scenes")
        except BookInputError as e:
            result.errors["scenes"] = e.errors
    return result


# --- Bohaterowie -------------------------------------------------------------------------------


def character_rows() -> list[dict[str, str]]:
    count = int(st.session_state.get(_COUNT, 0))
    return [
        {part: str(st.session_state.get(row_key(n, part)) or "").strip() for part in PARTS}
        for n in range(1, count + 1)
    ]


def character_files() -> list[Path | None]:
    """Plik z biblioteki każdego wiersza, jeśli bohater w wierszu jest taki jak w pliku;
    po zmianie pól plik parametrów dostaje opis, a nie odnośnik do pliku."""
    files: list[Path | None] = []
    for number, row in enumerate(character_rows(), start=1):
        name = st.session_state.get(row_key(number, "file"))
        path = None if name is None else Path(str(name))
        if path is not None and _read_character(path) != _character(row):
            path = None
        files.append(path)
    return files


def _character(row: dict[str, str]) -> Character | None:
    try:
        return Character.model_validate({k: v for k, v in row.items() if v})
    except ValidationError:
        return None


def _read_character(path: Path) -> Character | None:
    try:
        return parse_character(path.read_bytes(), path.name)
    except (OSError, BookInputError):
        return None


def _notes(*lines: tuple[str, str]) -> None:
    st.session_state[_NOTES] = list(lines)


def _set_row(number: int, character: Character | None, file: Path | None) -> None:
    for part in PARTS:
        value = None if character is None else getattr(character, part)
        st.session_state[row_key(number, part)] = value or ""
    st.session_state[row_key(number, "file")] = None if file is None else str(file)
    st.session_state.pop(row_key(number, "overwrite"), None)


def _add(character: Character | None = None, file: Path | None = None) -> bool:
    count = int(st.session_state.get(_COUNT, 0))
    if count >= MAX_CHARACTERS:
        _notes(("error", f"Książka może mieć najwyżej {MAX_CHARACTERS} bohaterów."))
        return False
    st.session_state[_COUNT] = count + 1
    _set_row(count + 1, character, file)
    return True


def _add_empty() -> None:
    _notes()
    _add()


def _remove(number: int) -> None:
    """Usuwa wiersz; dalsze wiersze przesuwają się w górę z polami i plikiem z biblioteki."""
    _notes()
    count = int(st.session_state.get(_COUNT, 0))
    for n in range(number, count):
        for part in (*PARTS, "file", "overwrite"):
            st.session_state[row_key(n, part)] = st.session_state.get(row_key(n + 1, part))
    for part in (*PARTS, "file", "overwrite"):
        st.session_state.pop(row_key(count, part), None)
    st.session_state[_COUNT] = max(count - 1, 0)


def _uploaded() -> None:
    """Plik jak `--character @plik` wypełnia nowy wiersz."""
    file = st.session_state.get(UPLOAD_KEY)
    if file is None:  # plik usunięty z pola
        return
    try:
        character = parse_character(file.getvalue(), file.name)
    except BookInputError as e:
        _notes(*(("error", line) for line in e.errors))
        return
    if _add(character):
        _notes(("success", f"Dodano bohatera z pliku {file.name}."))


def _from_library(directory: Path) -> None:
    name = st.session_state.get(LIBRARY_KEY)
    st.session_state[LIBRARY_KEY] = None  # ten sam plik da się wybrać jeszcze raz
    if name is None:
        return
    path = directory / str(name)
    try:
        character = parse_character(path.read_bytes(), path.name)
    except OSError as e:
        _notes(("error", f"Nie można odczytać {path}: {e.strerror}"))
        return
    except BookInputError as e:
        _notes(*(("error", line) for line in e.errors))
        return
    if _add(character, path):
        _notes(("success", f"Dodano bohatera z biblioteki: {path.name}."))


def _library_file(directory: Path, character: Character) -> Path:
    words = character.name or " ".join(character.look.split()[:4])
    return directory / f"{slugify(words, 'bohater')}.md"


def _save(number: int, directory: Path, overwrite: bool = False) -> None:
    """„Zapisz do biblioteki”: plik z nagłówkami; inny plik o tej nazwie tylko po potwierdzeniu."""
    _notes()
    character = _character(character_rows()[number - 1])
    if character is None:
        _notes(("error", f"Bohater {number}: wpisz wygląd, zanim zapiszesz go do biblioteki."))
        return
    path = _library_file(directory, character)
    st.session_state.pop(row_key(number, "overwrite"), None)
    if path.exists() and not overwrite:
        if _read_character(path) == character:
            st.session_state[row_key(number, "file")] = str(path)
            _notes(("success", f"Bohater {number} jest już w bibliotece: {path.name}."))
        else:
            st.session_state[row_key(number, "overwrite")] = str(path)
        return
    try:
        write_bytes_atomic(path, character_text(character).encode("utf-8"))
    except OSError as e:
        _notes(("error", f"Nie można zapisać {path}: {e.strerror}"))
        return
    st.session_state[row_key(number, "file")] = str(path)
    _notes(("success", f"Zapisano bohatera {number} w bibliotece: {path}."))


def _keep(number: int) -> None:
    st.session_state.pop(row_key(number, "overwrite"), None)


def _library(directory: Path) -> dict[str, str]:
    """Pliki biblioteki: nazwa → opis do listy (imię i początek wyglądu)."""
    if not directory.is_dir():
        return {}
    entries: dict[str, str] = {}
    for path in sorted(directory.iterdir()):
        if path.suffix.lstrip(".").lower() not in LIBRARY_TYPES or not path.is_file():
            continue
        character = _read_character(path)
        if character is None:
            entries[path.name] = f"{path.name} · błąd pliku"
            continue
        look = character.look if len(character.look) <= 50 else f"{character.look[:49]}…"
        who = f"{character.name} · " if character.name else ""
        entries[path.name] = f"{who}{look} ({path.name})"
    return entries


def characters_section(output_dir: Path, errors: list[str]) -> None:
    """Rozwijana sekcja „Bohaterowie” z wierszami, wgraniem pliku i biblioteką."""
    directory = library_dir(output_dir)
    count = int(st.session_state.get(_COUNT, 0))
    title = f"Bohaterowie ({count})" if count else "Bohaterowie (opcjonalnie)"
    with st.container(key=SECTION_KEY), st.expander(title, expanded=bool(count or errors)):
        st.caption(
            f"Najwyżej {MAX_CHARACTERS} bohaterów, którzy wracają na wielu stronach (FR-27). "
            "Wygląd opisz po angielsku: tylko on trafia do promptów grafik. Imię i charakter "
            "zna tylko model tekstowy (tytuł, sceny, opis, A+), nigdy model grafik."
        )
        for number in range(1, count + 1):
            _row(number, directory)
        with st.container(horizontal=True, vertical_alignment="bottom"):
            st.button(
                "Dodaj bohatera",
                key=ADD_KEY,
                icon=":material/person_add:",
                on_click=_add_empty,
                disabled=count >= MAX_CHARACTERS,
            )
            library = _library(directory)
            st.selectbox(
                "Z biblioteki",
                list(library),
                index=None,
                key=LIBRARY_KEY,
                format_func=lambda name: library.get(name, name),
                placeholder="Brak plików" if not library else "Wybierz bohatera",
                on_change=_from_library,
                args=(directory,),
                disabled=not library or count >= MAX_CHARACTERS,
                help=plain(f"Pliki bohaterów z katalogu {directory}."),
            )
        st.file_uploader(
            "Wgraj plik bohatera",
            type=list(LIBRARY_TYPES),
            key=UPLOAD_KEY,
            on_change=_uploaded,
            disabled=count >= MAX_CHARACTERS,
            help="Ten sam format co `--character @plik`: YAML lub JSON z polami look, name "
            "i personality albo tekst z nagłówkami # Look, # Name i # Personality.",
        )
        for kind, line in st.session_state.get(_NOTES, []):
            (st.success if kind == "success" else st.error)(plain(line))
        for line in errors:
            st.error(plain(line), icon=":material/error:")


def _row(number: int, directory: Path) -> None:
    with st.container(border=True):
        left, right = st.columns([3, 1])
        with left:
            st.text_area(
                f"Wygląd bohatera {number} (po angielsku)",
                key=row_key(number, "look"),
                height=68,
                placeholder="np. a small ginger kitten with a blue scarf",
            )
        with right:
            st.text_input("Imię", key=row_key(number, "name"))
        st.text_input(
            "Charakter",
            key=row_key(number, "personality"),
            placeholder="np. ciekawski i odważny",
        )
        file = st.session_state.get(row_key(number, "file"))
        if file is not None:
            st.caption(plain(f"Z biblioteki: {Path(str(file)).name}"))
        with st.container(horizontal=True):
            st.button(
                "Zapisz do biblioteki",
                key=row_key(number, "save"),
                icon=":material/bookmark_add:",
                on_click=_save,
                args=(number, directory),
            )
            st.button(
                "Usuń",
                key=row_key(number, "remove"),
                icon=":material/delete:",
                on_click=_remove,
                args=(number,),
            )
        pending = st.session_state.get(row_key(number, "overwrite"))
        if pending is not None:
            st.warning(plain(f"W bibliotece jest już inny bohater w pliku {pending}."))
            with st.container(horizontal=True):
                st.button(
                    "Nadpisz plik",
                    key=row_key(number, "overwrite_confirm"),
                    on_click=_save,
                    args=(number, directory, True),
                )
                st.button(
                    "Zostaw plik", key=row_key(number, "keep"), on_click=_keep, args=(number,)
                )


# --- Własne sceny ------------------------------------------------------------------------------


@dataclass(frozen=True)
class SceneKeys:
    """Klucze tabeli scen: formularz nowej książki (UI-10) albo nowe strony (UI-11)."""

    table: str  # `st.data_editor`
    upload: str  # `st.file_uploader`
    data: str  # wiersze bez poprawek z bieżącej tabeli
    notes: str  # (rodzaj, tekst) po wgraniu pliku


NEW_SCENES = SceneKeys(SCENES_TABLE, SCENES_UPLOAD, _SCENES_DATA, _SCENES_NOTES)


def scene_rows(keys: SceneKeys = NEW_SCENES) -> list[dict[str, Any]]:
    """Wiersze tabeli scen: dane startowe z poprawkami, dodanymi i usuniętymi wierszami."""
    rows = [dict(row) for row in st.session_state.get(keys.data, [])]
    state = st.session_state.get(keys.table)
    if not isinstance(state, dict):
        return rows
    for index, edits in (state.get("edited_rows") or {}).items():
        if int(index) < len(rows):
            rows[int(index)].update(edits)
    deleted = {int(index) for index in state.get("deleted_rows") or []}
    rows = [row for index, row in enumerate(rows) if index not in deleted]
    return rows + [dict(row) for row in state.get("added_rows") or []]


def scene_input(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Wiersze tabeli w formacie pliku `--scenes`; przedmioty po przecinku."""

    def text(value: Any) -> str:
        return "" if value is None else str(value).strip()

    scenes = []
    for row in rows:
        elements = [item.strip() for item in text(row.get("elements")).split(",")]
        cast = row.get("characters") or []
        scenes.append(
            {
                "title": text(row.get("title")),
                "scene": text(row.get("scene")),
                "elements": [item for item in elements if item],
                "characters": [str(name) for name in cast if str(name).strip()],
            }
        )
    return scenes


def _table_rows(scenes: list[UserScene]) -> list[dict[str, Any]]:
    return [
        {
            "title": s.title,
            "scene": s.scene,
            "elements": ", ".join(s.elements),
            "characters": list(s.characters),
        }
        for s in scenes
    ]


def fold_scenes(keys: SceneKeys = NEW_SCENES) -> None:
    """Poprawki z tabeli trafiają do danych startowych, a stan tabeli znika: tabela, której
    nie widać, traci stan, a po powrocie sceny mają zostać."""
    st.session_state[keys.data] = scene_rows(keys)
    st.session_state.pop(keys.table, None)


def clear_scenes(keys: SceneKeys) -> None:
    """Pusta tabela, np. po starcie kroku z jej scenami."""
    for key in (keys.data, keys.table, keys.notes):
        st.session_state.pop(key, None)


def _scenes_toggled() -> None:
    st.session_state[_SCENES_NOTES] = []
    if not st.session_state.get(SCENES_ON):  # tabela znika z tej strony
        fold_scenes()


def _scenes_uploaded(keys: SceneKeys) -> None:
    """Plik jak `--scenes` zastępuje tabelę; dalej można ją poprawiać."""
    file = st.session_state.get(keys.upload)
    if file is None:
        return
    try:
        scenes = read_scenes(file.getvalue(), file.name)
    except BookInputError as e:
        st.session_state[keys.notes] = [("error", line) for line in e.errors]
        return
    st.session_state[keys.data] = _table_rows(scenes)
    st.session_state.pop(keys.table, None)
    count = len(scenes)
    st.session_state[keys.notes] = [("success", f"Wczytano sceny z pliku {file.name}: {count}.")]


def scenes_on() -> bool:
    return bool(st.session_state.get(SCENES_ON))


def scene_count() -> int:
    return len(scene_rows())


def scenes_section(cast: list[str], errors: list[str]) -> None:
    """Przełącznik „Mam własne sceny”, tabela scen i wgranie pliku."""
    st.toggle(
        "Mam własne sceny",
        key=SCENES_ON,
        on_change=_scenes_toggled,
        help="Model nie wymyśla wtedy scen: tłumaczy Twoje do promptów i rysuje po jednej na "
        "stronę, w Twojej kolejności (FR-26). Liczba stron to liczba scen.",
    )
    if not scenes_on():
        return
    scenes_table(NEW_SCENES, cast, errors)


def scenes_table(keys: SceneKeys, cast: list[str], errors: list[str]) -> None:
    """Tabela scen, wgranie pliku i błędy pod nimi (UI-10, UI-11)."""
    columns: dict[str, Any] = {
        "title": st.column_config.TextColumn("Tytuł", required=True),
        "scene": st.column_config.TextColumn("Scena", required=True, width="large"),
        "elements": st.column_config.TextColumn("Przedmioty (po przecinku)"),
    }
    if cast:
        columns["characters"] = st.column_config.MultiselectColumn(
            "Bohaterowie w scenie", options=cast
        )
    rows = st.session_state.get(keys.data, [])
    # Kolumny z typem: pusta tabela bez typów nie przyjmuje tekstu, a ma dać się wypełnić.
    data = pd.DataFrame(
        {
            name: pd.Series([row.get(name) for row in rows], dtype="string")
            for name in ("title", "scene", "elements")
        }
        | {
            "characters": pd.Series(
                [list(row.get("characters") or []) for row in rows], dtype="object"
            )
        }
    )
    st.caption(
        "Sceny w dowolnym języku, po jednej na stronę. Numer sceny w błędzie to numer wiersza "
        "od góry."
    )
    st.data_editor(
        data,
        key=keys.table,
        num_rows="dynamic",
        hide_index=True,
        column_config=columns,
        column_order=list(columns),
        width="stretch",
        alt="Własne sceny",
    )
    st.file_uploader(
        "Wgraj plik scen",
        type=["yaml", "yml", "json"],
        key=keys.upload,
        on_change=_scenes_uploaded,
        args=(keys,),
        help="Ten sam format co `--scenes`: lista z polami title, scene, elements "
        "i characters. Zastępuje tabelę.",
    )
    for kind, line in st.session_state.get(keys.notes, []):
        (st.success if kind == "success" else st.error)(plain(line))
    for line in errors:
        st.error(plain(line), icon=":material/error:")
