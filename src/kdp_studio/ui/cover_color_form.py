"""Kolory napisów przodu okładki i biała otoczka tytułu w UI (UI-7c, #166; FR-31 #167).

Próbki to przyciski w kolorach palety ostatniej okładki: kliknięcie wpisuje kolor do pola
`st.color_picker`. Wartości startowe są z ostatniej okładki (`cover.text_options`), bez niej
z parametrów książki, a na końcu z settings.yaml, żeby okładka złożona z UI nie cofała
kolorów ustawionych w CLI. Zmiana książki albo tych wartości ustawia kontrolki od nowa.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import streamlit as st

from kdp_studio.book_input import CoverInput
from kdp_studio.config import NAMED_COLORS, CoverSettings, color_text, parse_color
from kdp_studio.pipeline.cover import contrast_ratio
from kdp_studio.services.state import BookState
from kdp_studio.ui.redo import RedoKind

RGB = tuple[int, int, int]

PICK = "pick"  # „wybierz kolor”: wartość z pola obok
TITLE_COLORS = {"palette": "z grafiki", "config": "z ustawień"}  # --title-color
TITLE_CHOICES = {**TITLE_COLORS, PICK: "wybierz kolor"}
FILL_CHOICES = {"auto": "auto", PICK: "wybierz kolor"}  # --badge-fill
TEXT_CHOICES = {"config": "z ustawień", PICK: "wybierz kolor"}  # --badge-text
BADGE_EXTRA = (NAMED_COLORS["white"], NAMED_COLORS["light-blue"])


@dataclass(frozen=True)
class _Start:
    """Wartość startowa jednego wyboru: tryb i kolor w polu."""

    choice: str
    color: str  # #rrggbb, jak zwraca `st.color_picker`


def _picker(rgb: RGB) -> str:
    return color_text(rgb).lower()


def _start(value: str | None, modes: Sequence[str], fallback: str, color: RGB) -> _Start:
    if value is None:
        return _Start(fallback, _picker(color))
    if value in modes:
        return _Start(value, _picker(color))
    return _Start(PICK, _picker(parse_color(value)))


def _starts(
    section: CoverInput, settings: CoverSettings, state: BookState
) -> tuple[dict[str, _Start], bool]:
    """Wybory i otoczka, od których zaczynają kontrolki tej książki."""
    cover = state.manifest.cover
    options = None if cover is None else cover.text_options
    if options is not None:
        title, fill, text = options.title_color, options.badge_fill, options.badge_text
        halo = options.title_halo
    else:
        title = section.title_color or settings.title_color
        fill = section.badge_fill or settings.age_badge.fill
        text = section.badge_text
        halo = settings.title_halo if section.title_halo is None else section.title_halo
    drawn_title = None if cover is None or cover.title_colors is None else cover.title_colors.title
    badge_info = None if cover is None else cover.age_badge
    drawn_fill = settings.age_badge.fill_rgb if badge_info is None else badge_info.fill_rgb
    starts = {
        "title_color": _start(
            title, list(TITLE_COLORS), "palette", drawn_title or NAMED_COLORS["white"]
        ),
        "badge_fill": _start(fill, ("auto",), "auto", drawn_fill),
        "badge_text": _start(text, (), "config", settings.age_badge.text_rgb),
    }
    return starts, halo


_CHOICES = {"title_color": TITLE_CHOICES, "badge_fill": FILL_CHOICES, "badge_text": TEXT_CHOICES}


def _pick_key(kind: RedoKind, name: str) -> str:
    return kind.key(f"{name}_pick")


def prepare(kind: RedoKind, section: CoverInput, settings: CoverSettings, state: BookState) -> None:
    """Stan kontrolek przed ich narysowaniem."""
    starts, halo = _starts(section, settings, state)
    source_key = kind.key("colors_from")
    source = (str(state.path), tuple(starts.values()), halo)
    changed = st.session_state.get(source_key) != source
    st.session_state[source_key] = source
    for name, start in starts.items():
        key = kind.key(name)
        # Także None: Streamlit potrafi zostawić pusty stan kontrolki, która znikła z karty.
        if changed or st.session_state.get(key) not in _CHOICES[name]:
            st.session_state[key] = start.choice
        if changed or not st.session_state.get(_pick_key(kind, name)):
            st.session_state[_pick_key(kind, name)] = start.color
    halo_key = kind.key("title_halo")
    if changed or halo_key not in st.session_state:
        st.session_state[halo_key] = halo


def _use(pick_key: str, color: str) -> None:
    st.session_state[pick_key] = color


def _color_field(
    kind: RedoKind, name: str, label: str, swatches: Sequence[RGB], busy: bool
) -> None:
    """Próbki do kliknięcia i pole na dowolny kolor."""
    pick_key = _pick_key(kind, name)
    css = []
    with st.container(horizontal=True, vertical_alignment="bottom"):
        st.color_picker(label, key=pick_key, disabled=busy)
        for index, rgb in enumerate(dict.fromkeys(swatches)):
            key = kind.key(f"{name}_swatch_{index}")
            st.button(
                color_text(rgb),
                key=key,
                on_click=_use,
                args=(pick_key, _picker(rgb)),
                disabled=busy,
            )
            dark = contrast_ratio(np.array(rgb), np.array((0, 0, 0))) >= 4.5
            # Także po najechaniu i kliknięciu: style motywu przykryłyby kolor próbki.
            selectors = ",".join(
                f".st-key-{key} button{state}"
                for state in ("", ":hover", ":focus", ":focus:not(:active)", ":active")
            )
            css.append(
                f"{selectors}{{background:{color_text(rgb)}!important;"
                f"color:{'#000' if dark else '#fff'}!important;border:1px solid #888}}"
            )
    if css:
        st.html(f"<style>{''.join(css)}</style>")


def _palette(state: BookState) -> list[RGB]:
    cover = state.manifest.cover
    return [] if cover is None or cover.palette is None else [c.rgb for c in cover.palette]


def _choice(kind: RedoKind, name: str, label: str, busy: bool, help_text: str) -> str:
    choices = _CHOICES[name]
    st.segmented_control(
        label,
        list(choices),
        key=kind.key(name),
        format_func=choices.__getitem__,
        required=True,
        help=help_text,
        disabled=busy,
    )
    return str(st.session_state[kind.key(name)])


def _value(kind: RedoKind, name: str, choice: str) -> str:
    """Tryb albo wybrany kolor jako `#RRGGBB`."""
    if choice != PICK:
        return choice
    return color_text(parse_color(str(st.session_state[_pick_key(kind, name)])))


def title_controls(kind: RedoKind, state: BookState, busy: bool) -> tuple[str, bool]:
    """(kolor tytułu dla `--title-color`, biała otoczka)."""
    choice = _choice(
        kind,
        "title_color",
        "Kolor tytułu",
        busy,
        "Z grafiki: nasycony kolor z pokolorowanego przodu, inny niż tło za tytułem. "
        "Z ustawień: cover.title_fill_rgb i subtitle_fill_rgb. Obrys liter zawsze czarny.",
    )
    if choice == PICK:
        _color_field(kind, "title_color", "Własny kolor tytułu", _palette(state), busy)
    halo_key = kind.key("title_halo")
    st.toggle(
        "Biała otoczka tytułu",
        key=halo_key,
        help="Odcina tytuł od ruchliwej grafiki pod nim (cover.title_halo_pt).",
        disabled=busy,
    )
    return _value(kind, "title_color", choice), bool(st.session_state[halo_key])


def badge_controls(
    kind: RedoKind, settings: CoverSettings, state: BookState, off: bool
) -> tuple[str, str | None]:
    """(wypełnienie dla `--badge-fill`, napis dla `--badge-text`; None: z ustawień). Pod wyborem
    kontrast napisu z podanym wypełnieniem, z progiem jak w poleceniu `cover`."""
    swatches = [*_palette(state), *BADGE_EXTRA]
    fill = _choice(
        kind,
        "badge_fill",
        "Wypełnienie plakietki",
        off,
        "Auto: kolor z palety przodu, który odcina się od tła i od napisu.",
    )
    if fill == PICK:
        _color_field(kind, "badge_fill", "Własny kolor plakietki", swatches, off)
    text = _choice(
        kind,
        "badge_text",
        "Kolor napisu plakietki",
        off,
        "Z ustawień: cover.age_badge.text_rgb. Obrys liter zawsze czarny.",
    )
    if text == PICK:
        _color_field(kind, "badge_text", "Własny kolor napisu", swatches, off)
    fill_value = _value(kind, "badge_fill", fill)
    text_value = None if text != PICK else _value(kind, "badge_text", text)
    if fill == PICK and not off:
        text_rgb = settings.age_badge.text_rgb if text_value is None else parse_color(text_value)
        ratio = float(contrast_ratio(np.array(parse_color(fill_value)), np.array(text_rgb)))
        if ratio < settings.title_min_contrast:
            st.warning(
                f"Kontrast napisu plakietki z wypełnieniem to {ratio:.1f}:1, zalecane "
                f"co najmniej {settings.title_min_contrast:g}:1."
            )
        else:
            st.caption(f"Kontrast napisu plakietki z wypełnieniem: {ratio:.1f}:1.")
    return fill_value, text_value
