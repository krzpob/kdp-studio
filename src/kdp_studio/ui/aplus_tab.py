"""A+ Content z opcjami, poprawkami tekstów i podglądem (FR-25, UI-7; FR-24).

Ramka kroku `aplus`: grafiki kolumn z modelu, pokolorowana strona, QA, jakość i książki do
tabeli porównawczej, potem plan z kosztem i „Potwierdź” (zasada 4 z docs/ui.md). Teksty
z `aplus/texts.yaml` poprawia formularz przez `save_aplus_texts()` w procesie strony, jak
ręczna edycja pliku (zasada 2); kolejny krok A+ je zostawia. Podgląd pokazuje moduły jak na
stronie produktu, na komputerze i na telefonie, oraz ściągę `aplus.html` do kopiowania.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import streamlit as st

from kdp_studio.book_input import AplusBookInput, BookInput
from kdp_studio.config import AplusComparisonBook, AplusLayout, AppConfig
from kdp_studio.pipeline.aplus import aplus_blockers
from kdp_studio.pipeline.aplus_models import AplusCopy
from kdp_studio.pipeline.aplus_text import banner_copies
from kdp_studio.services.aplus import (
    AplusRequest,
    AplusTexts,
    SaveAplusTextsRequest,
    aplus_plan,
    previous_options,
    save_aplus_texts,
)
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.state import BookState, book_list
from kdp_studio.ui.aplus_view import PHONE_PX, editor_page
from kdp_studio.ui.ideas_tab import NOT_SAVED, SAVED, SaveNotes
from kdp_studio.ui.labels import plain
from kdp_studio.ui.redo import NoteProgress, RedoKind, image_options, plan_box

APLUS = RedoKind(
    "aplus",
    "aplus",
    "aplus",
    ("moduł", "moduły", "modułów"),
    "A+ Content",
    "z ponowieniami QA",
    free="Bez wywołań API: program złoży grafiki modułów i podgląd z obecnych tekstów.",
)
COMPARE_KEY = APLUS.key("compare")
LAYOUT_KEY = APLUS.key("layout")
LAYOUTS: dict[AplusLayout, str] = {"classic": "Klasyczny", "banners": "Trzy banery z napisami"}
BANNER_TITLES = {
    "banner_cover": "Baner z okładką",
    "banner_colored": "Baner przed i po",
    "banner_pages": "Baner ze stronami",
}
TEXTS_EDIT = "aplus_texts_edit"
TEXTS_FORM = "aplus_texts_form"
TEXTS_SAVE = "aplus_texts_save"
VIEW_KEY = "aplus_view"
DESKTOP, PHONE, COPY = "Komputer", "Telefon", "Do kopiowania"
_FOR = "aplus_texts_for"  # książka i suma texts.yaml, z których są pola formularza
_RESULT = "aplus_texts_result"
_TEXT_PREFIX = "aplus_text_"


def text_key(path: str) -> str:
    """Klucz pola tekstu A+, np. `aplus_text_features_columns_0_body` dla
    `features.columns.0.body`; bez kropek, bo klucz jest też klasą CSS (`st-key-…`)."""
    return _TEXT_PREFIX + path.replace(".", "_")


# --- Krok A+ ---------------------------------------------------------------------------------


def aplus_box(state: BookState, busy: bool) -> None:
    """Ramka kroku A+; książka bez gotowych stron i okładki dostaje listę braków."""
    blockers = aplus_blockers(state.path, state.manifest)
    if blockers:
        st.info(
            "A+ Content powstaje po stronach i okładce:\n"
            + "\n".join(f"- {plain(line)}" for line in blockers)
        )
        return
    plan_box(
        APLUS,
        state,
        "**A+ Content**",
        (),
        busy,
        options=lambda config: _options(config, state, busy),
        request=lambda values: _request(state, values),
        plan=lambda config, req: aplus_plan(config, req, NoteProgress()),
        help_text="Grafiki modułów składa program ze stron i okładki, teksty pisze model "
        "(raz; poprawione ręcznie zostają). Grafiki kolumn z modelu, tło banerów i pokolorowana "
        "strona są płatne.",
        confirm="zrób A+",
    )


def _published_books(state: BookState) -> dict[str, str]:
    """Inne książki z tego katalogu, oznaczone jako opublikowane (FR-28): nazwa → ASIN.
    Tabela porównawcza bierze ASIN z ich manifestów, więc nic się nie wpisuje ręcznie."""
    books = {}
    for summary in book_list(state.path.parent):
        manifest = summary.manifest
        if summary.name != state.path.name and manifest and manifest.published is not None:
            books[summary.name] = manifest.published.asin
    return books


def _options(config: AppConfig, state: BookState, busy: bool) -> tuple[Any, ...]:
    manifest = state.manifest
    settings = config.settings.aplus
    info = manifest.aplus
    previous = previous_options(manifest)
    layout = _layout(previous.layout or settings.layout, busy)
    made = info is not None and bool(info.feature_images)
    quality = info.feature_images[0].quality if info and info.feature_images else None
    if layout == "banners":  # inna jakość niż poprzednio to nowe, płatne tło
        backdrop = info.banners.backdrop if info and info.banners else None
        quality = backdrop.quality if backdrop is not None else None
    qa, quality = image_options(APLUS, config, settings.features.qa, quality, busy)
    feature_key, color_key = APLUS.key("feature_images"), APLUS.key("color_page")
    st.session_state.setdefault(feature_key, made or settings.features.source == "generated")
    st.session_state.setdefault(color_key, bool(previous.color_page) or settings.color_page)
    if layout == "classic":
        with st.container(horizontal=True):
            st.toggle(
                "Grafiki kolumn z modelu obrazu",
                key=feature_key,
                help="Zdjęcia książki w użyciu z motywów profilu wieku; bez tego kolumny to "
                "strony.",
                disabled=busy,
            )
            st.toggle("Pokolorowana strona w kolumnie", key=color_key, disabled=busy)
    else:
        st.caption(
            "Okładka z hasłem, ta sama strona przed i po pokolorowaniu i trzy strony książki. "
            "Model obrazu rysuje jedno tło i koloruje stronę, napisy wstawia program."
        )
    others = _published_books(state)
    given = [Path(book.book).name for book in previous.comparison or []]
    value = st.session_state.get(COMPARE_KEY, [name for name in given if name in others])
    st.session_state[COMPARE_KEY] = [name for name in value if name in others]
    st.multiselect(
        "Tabela porównawcza: Twoje opublikowane książki (2–6 razem z tą)",
        list(others),
        key=COMPARE_KEY,
        format_func=lambda name: f"{name} ({others[name]})",
        max_selections=5,
        placeholder="bez tabeli (zamiast niej drugi mockup)"
        if layout == "classic"
        else "bez tabeli",
        help="Lista pokazuje książki oznaczone przyciskiem „Opublikowano”; ASIN program "
        "bierze z ich manifestów.",
        disabled=busy,
    )
    if not others:
        st.caption(
            "Tabela porównawcza potrzebuje innych książek oznaczonych jako opublikowane "
            "(przycisk „Opublikowano” na ich stronie)."
        )
    chosen = tuple(str(name) for name in st.session_state[COMPARE_KEY])
    feature = bool(st.session_state[feature_key])
    return qa, quality, feature, bool(st.session_state[color_key]), chosen, layout


def _layout(current: AplusLayout, busy: bool) -> AplusLayout:
    """Wybór układu; domyślnie dotychczasowy układ książki."""
    if st.session_state.get(LAYOUT_KEY) not in LAYOUTS:
        st.session_state[LAYOUT_KEY] = current
    st.segmented_control(
        "Układ",
        list(LAYOUTS),
        key=LAYOUT_KEY,
        format_func=LAYOUTS.__getitem__,
        required=True,
        disabled=busy,
    )
    return cast(AplusLayout, st.session_state[LAYOUT_KEY])


def _request(state: BookState, values: tuple[Any, ...]) -> AplusRequest:
    qa, quality, feature, color, chosen, layout = values
    books = [AplusComparisonBook(book=str(state.path.parent / name)) for name in chosen]
    classic = layout == "classic"
    section = AplusBookInput(
        layout=layout,
        # Przełączniki układu klasycznego są ukryte, więc nie wysyłają starego wyboru.
        color_page=color if classic else None,
        feature_images=feature if classic else None,
        qa=qa,
        image_quality=quality,
        comparison=books or None,
    )
    return AplusRequest(book=state.path, values=BookInput(aplus=section))


# --- Teksty A+ -------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Field:
    path: str  # np. header_fan.headline, overlay_facts.items, alt.features_2
    label: str
    value: str
    limit: int | None
    long: bool = False  # pole wielowierszowe


@dataclass(frozen=True)
class _Saved:
    book: str
    errors: list[str]
    notes: SaveNotes = field(default_factory=SaveNotes)


def _fields(copy: AplusCopy, config: AppConfig) -> list[_Field]:
    limits = config.settings.aplus.limits
    fields: list[_Field] = []
    names = {"header_fan": "Nagłówek z okładkami", "header_pages": "Nagłówek ze stronami"}
    for name, title in names.items():
        header = getattr(copy, name)
        if header is not None:
            fields += [
                _Field(
                    f"{name}.headline",
                    f"{title}: nad obrazem",
                    header.headline,
                    limits.header.headline,
                ),
                _Field(
                    f"{name}.subheadline",
                    f"{title}: pod obrazem",
                    header.subheadline,
                    limits.header.headline,
                ),
                _Field(f"{name}.body", f"{title}: tekst", header.body, limits.header.body, True),
            ]
    overlay = copy.overlay_facts
    if overlay is not None:
        fields += [
            _Field(
                "overlay_facts.headline",
                "Nakładka: nagłówek",
                overlay.headline,
                limits.overlay.headline,
            ),
            _Field(
                "overlay_facts.items",
                "Nakładka: fakty, po jednym w wierszu",
                "\n".join(overlay.items),
                limits.overlay.body,
                True,
            ),
        ]
    features = copy.features
    if features is not None:
        fields.append(
            _Field(
                "features.headline",
                "Kolumny: nagłówek modułu",
                features.headline,
                limits.columns.module_headline,
            )
        )
        for k, column in enumerate(features.columns):
            fields += [
                _Field(
                    f"features.columns.{k}.headline",
                    f"Kolumna {k + 1}: nagłówek",
                    column.headline,
                    limits.columns.headline,
                ),
                _Field(
                    f"features.columns.{k}.body",
                    f"Kolumna {k + 1}: tekst",
                    column.body,
                    limits.columns.body,
                    True,
                ),
            ]
    sizes = config.settings.aplus.banners.limits
    for name, banner in banner_copies(copy):
        title = BANNER_TITLES[name]
        fields.append(
            _Field(f"{name}.headline", f"{title}: hasło", banner.headline, sizes.headline)
        )
        line = _Field(
            f"{name}.subheadline", f"{title}: podtytuł", banner.subheadline, sizes.subheadline
        )
        if name == "banner_cover":  # zdanie złożył program, limit go nie dotyczy
            line = _Field(line.path, f"{title}: liczba stron i wiek", line.value, None)
        if name != "banner_colored":
            fields.append(line)
    for key, text in copy.alt.items():
        fields.append(_Field(f"alt.{key}", f"Tekst alternatywny: {key}", text, limits.alt_text))
    return fields


def _edited(copy: AplusCopy, fields: list[_Field]) -> dict[str, Any]:
    """Treść texts.yaml z wartościami pól formularza."""
    data = copy.model_dump(mode="json")
    for item in fields:
        value = str(st.session_state.get(text_key(item.path), item.value))
        *parents, last = item.path.split(".")
        target: Any = data
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        if item.path == "overlay_facts.items":
            target[last] = [line.strip() for line in value.splitlines() if line.strip()]
        elif isinstance(target, list):
            target[int(last)] = value
        else:
            target[last] = value
    return data


def texts_editor(state: BookState, texts: AplusTexts, busy: bool) -> None:
    """Formularz tekstów z aplus/texts.yaml."""
    for line in texts.errors:
        st.error(plain(line))
    copy = texts.copy
    if copy is None:
        return
    shown = (str(state.path), texts.sha256)
    if st.session_state.get(_FOR) != shown:  # plik zmienił się: pola biorą nową treść
        for key in [k for k in st.session_state if str(k).startswith(_TEXT_PREFIX)]:
            del st.session_state[key]
        st.session_state[_FOR] = shown
    try:
        config = read_config()
    except AppError as e:
        for line in e.errors:
            st.error(plain(line))
        return
    fields = _fields(copy, config)
    if texts.edited:
        st.caption(
            "Teksty są poprawione ręcznie: krok A+ ich nie zmieni, a podgląd do kopiowania "
            "i manifest weźmie je przy następnym kroku A+ (bez kosztu)."
        )
    edit = st.expander("Popraw teksty A+", key=TEXTS_EDIT, on_change="rerun")
    if not edit.open:
        _show_saved(state)
        return
    with edit:
        with st.form(TEXTS_FORM, border=False):
            for item in fields:
                key = text_key(item.path)
                st.session_state.setdefault(key, item.value)
                label = item.label + ("" if item.limit is None else f" (do {item.limit} znaków)")
                widget = st.text_area if item.long else st.text_input
                widget(label, key=key, disabled=busy)
            st.form_submit_button(
                "Zapisz teksty A+",
                key=TEXTS_SAVE,
                type="primary",
                icon=":material/save:",
                on_click=_save,
                args=(state, copy, fields, texts.sha256),
                disabled=busy,
            )
        _show_saved(state)


def _save(state: BookState, copy: AplusCopy, fields: list[_Field], sha: str | None) -> None:
    notes = SaveNotes()
    request = SaveAplusTextsRequest(
        book=state.path, texts=_edited(copy, fields), expected_sha256=sha
    )
    try:
        save_aplus_texts(read_config(), request, notes)
    except AppError as e:
        st.session_state[_RESULT] = _Saved(str(state.path), e.errors, notes)
        return
    st.session_state[_RESULT] = _Saved(str(state.path), [], notes)


def _show_saved(state: BookState) -> None:
    result = st.session_state.get(_RESULT)
    if not isinstance(result, _Saved) or result.book != str(state.path):
        return
    with st.container(key=f"{TEXTS_SAVE}_result"):
        if result.errors:
            st.error("\n".join(f"- {plain(line)}" for line in result.errors), title=NOT_SAVED)
            return
        st.success("\n".join(f"- {plain(line)}" for line in result.notes.infos), title=SAVED)
        if result.notes.warnings:
            st.warning("\n".join(f"- {plain(line)}" for line in result.notes.warnings))


# --- Podgląd ---------------------------------------------------------------------------------


def preview(state: BookState, texts: AplusTexts, copy_page: str | None) -> None:
    """Moduły jak na stronie produktu (komputer, telefon) i ściąga `aplus.html`."""
    info = state.manifest.aplus
    views = [view for view in (DESKTOP, PHONE) if info is not None]
    if copy_page is not None:
        views.append(COPY)
    if not views:
        return
    st.session_state.setdefault(VIEW_KEY, views[0])
    if st.session_state[VIEW_KEY] not in views:
        st.session_state[VIEW_KEY] = views[0]
    view = st.segmented_control("Podgląd", views, key=VIEW_KEY, required=True)
    if view == COPY and copy_page is not None:
        # Ramka uruchamia skrypt przycisków kopiowania. Plik składa program, a teksty od
        # modelu są w nim zakodowane (`aplus_preview`).
        st.iframe(copy_page, height=1000)
        return
    assert info is not None
    try:
        overlay = read_config().settings.aplus.overlay_facts
    except AppError:
        overlay = None
    copy = texts.copy or info.texts
    page = editor_page(
        info,
        copy,
        state.path,
        phone=view == PHONE,
        text_side=overlay.text_side if overlay else "right",
        text_width=overlay.text_width if overlay else 0.33,
    )
    st.caption(
        "Grafiki z ostatniego kroku A+, teksty z aplus/texts.yaml"
        + (" (z poprawkami)" if texts.edited else "")
        + ". Amazon może ułożyć moduły trochę inaczej."
    )
    st.iframe(page, width=PHONE_PX if view == PHONE else "stretch", height=1200)
