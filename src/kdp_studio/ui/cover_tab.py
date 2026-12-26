"""Okładka z opcjami (FR-25, UI-7; FR-15): strony, kolor, tekst na tyle, pas na grzbiecie,
kolory napisów i otoczka tytułu (UI-7c), szablon KDP, QA i jakość, potem plan z kosztem
i „Potwierdź”. Pod ramką podsumowanie z miniaturką jak w wynikach Amazona, szerokością tytułu
i paletą (UI-7a, #135).

Te same widżety ma karta „Okładka” i krok okładki w kreatorze (UI-6), każde z własnym
przedrostkiem kluczy. Wartości startowe są z parametrów książki (`manifest.input.cover`),
a bez nich z settings.yaml, jak w poleceniu `cover`. Okładka bez koloru nie woła modeli,
więc taki plan też da się potwierdzić.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import streamlit as st
from PIL import Image

from kdp_studio.book_input import BookInput, CoverInput
from kdp_studio.config import TAGLINE_MAX_CHARS, AppConfig, CoverSettings
from kdp_studio.pipeline.book import find_page
from kdp_studio.pipeline.cover_colors import hex_color
from kdp_studio.pipeline.cover_title import split_title
from kdp_studio.pipeline.manifest import CoverInfo
from kdp_studio.services.common import read_config
from kdp_studio.services.cover import CoverRequest, cover_plan
from kdp_studio.services.errors import DataError
from kdp_studio.services.state import BookState
from kdp_studio.ui import cover_color_form
from kdp_studio.ui.cover_color_form import TITLE_COLORS
from kdp_studio.ui.labels import COVER_STATUS, badge, plain
from kdp_studio.ui.published import FORCE_LABEL, force_box
from kdp_studio.ui.redo import NoteProgress, RedoKind, image_options, plan_box

NOUN = ("okładkę", "okładki", "okładek")
FREE = (
    "Plan bez wywołań API: program sam składa okładkę (szkic bez koloru albo z zapisanych "
    "grafik), bez kosztu."
)
COVER = RedoKind("cover", "cover", "cover", NOUN, "Okładka", "z ponowieniami", free=FREE)
AUTO = "auto"  # strona przodu, którą wybierze program albo model z wizją
# Skąd kolor tytułu narysowanej okładki; „podany ręcznie” to --title-color z kolorem.
COLOR_SOURCES = {**TITLE_COLORS, "manual": "podany ręcznie"}
SUBTITLE_MODES = {  # --subtitle-mode (FR-31)
    "auto": "auto",
    "text": "podtytuł",
    "badge": "plakietka",
    "badge_small_subtitle": "plakietka i mały podtytuł",
    "none": "bez podtytułu",
}
BADGE_LABELS = {"ages": "AGES 6-8", "kids": "FOR KIDS 6-8"}  # --badge-label, w języku rynku
BADGE_SHAPES = {  # --badge-shape
    "auto": "z motywu",
    "starburst": "gwiazda",
    "cloud": "chmurka",
    "circle": "koło",
    "snowflake": "płatek śniegu",
    "heart": "serce",
    "egg": "jajko",
    "splat": "plama",
}
TITLE_STYLE_LABELS = {
    "ribbon": "Wstążka",
    "band": "Pasek",
    "color": "Inny kolor",
    "none": "Bez wyróżnienia",
}
THUMB_KEY = "cover_thumb"
PALETTE_KEY = "cover_palette"
SUBTITLE_KEY = "cover_subtitle"


def ready_pages(state: BookState) -> list[str]:
    """Strony, z których może powstać okładka: gotowe, z plikiem strony."""
    return [p.info.name for p in state.pages if p.info.status == "ok" and p.final is not None]


def _page_name(state: BookState, value: str | int | None) -> str | None:
    if value is None:
        return None
    page = find_page(state.manifest, str(value))
    return None if page is None else page.name


def _keep(key: str, allowed: Sequence[Any], default: Any) -> None:
    """Wartość startowa widżetu wyboru; stara wartość spoza listy (inna książka) znika."""
    value = st.session_state.get(key, default)
    if isinstance(value, list):
        value = [item for item in value if item in allowed]
    elif value not in allowed:
        value = default
    st.session_state[key] = value


def cover_options(
    kind: RedoKind, config: AppConfig, state: BookState, busy: bool
) -> tuple[Any, ...]:
    """Opcje polecenia `cover`; zwraca (qa, jakość, kolor, wybór modelem, przód, miniatury,
    tekst na tyle, pas na grzbiecie, szablon, kolor tytułu, napisy przodu (FR-31), otoczka
    tytułu i kolory plakietki (UI-7c), zgoda na okładkę opublikowanej książki)."""
    section = state.manifest.input.cover or CoverInput()
    settings = config.settings.cover
    qa, quality = image_options(
        kind,
        config,
        settings.qa if section.qa is None else section.qa,
        section.image_quality,
        busy,
    )
    toggles = {
        "color": ("Kolor z modelu obrazu", section.color, settings.colorize),
        "select": ("Strony wybiera model z wizją", section.select_pages, settings.select_pages),
        "back_text": ("Opis książki na tyle", section.back_text, settings.back_text),
        "spine_band": ("Pas koloru na grzbiecie", section.spine_band, settings.spine_band.enabled),
    }
    values: dict[str, bool] = {}
    with st.container(horizontal=True):
        for name, (label, given, default) in toggles.items():
            key = kind.key(name)
            st.session_state.setdefault(key, default if given is None else given)
            st.toggle(label, key=key, disabled=busy)
            values[name] = bool(st.session_state[key])
    pages = ready_pages(state)
    page_key, thumbs_key = kind.key("page"), kind.key("thumbs")
    _keep(page_key, [AUTO, *pages], _page_name(state, section.page) or AUTO)
    given_thumbs = [_page_name(state, value) for value in section.thumbnails or []]
    _keep(thumbs_key, pages, [name for name in given_thumbs if name is not None])
    with st.container(horizontal=True):
        st.selectbox(
            "Strona na przodzie",
            [AUTO, *pages],
            key=page_key,
            format_func=lambda name: "wybierze program" if name == AUTO else name,
            disabled=busy,
        )
        st.multiselect(
            "Miniatury na tyle (3 albo 4)",
            pages,
            key=thumbs_key,
            max_selections=4,
            placeholder="wybierze program",
            disabled=busy,
        )
    cover_color_form.prepare(kind, section, settings, state)
    title, halo = cover_color_form.title_controls(kind, state, busy)
    badge_values = _badge_options(kind, section, settings, state, busy)
    badge_colors = cover_color_form.badge_controls(
        kind, settings, state, busy or badge_values[0] == "text"
    )
    title_layout = _title_layout_options(kind, config, section, state, busy)
    template_key = kind.key("template")
    st.session_state.setdefault(template_key, section.template or "")
    st.text_input(
        "Szablon okładki z KDP (ścieżka do pliku PNG, nieobowiązkowy)",
        key=template_key,
        placeholder="np. ~/Downloads/PAPERBACK_8.5x11_52_BW_WHITE_….png",
        help="Program sprawdzi, czy wymiary okładki zgadzają się z szablonem z kalkulatora KDP.",
        disabled=busy,
    )
    page = str(st.session_state[page_key])
    thumbs = tuple(str(name) for name in st.session_state[thumbs_key])
    template = str(st.session_state[template_key]).strip()
    if values["select"] and page != AUTO and thumbs:
        st.caption("Przód i miniatury są wybrane ręcznie, więc model z wizją ich nie zmieni.")
    force = force_box(  # FR-28: okładka w KDP jest już wgrana
        state,
        kind.prefix,
        "jej okładka jest już w KDP. Nowa musi mieć opublikowany tytuł, podtytuł i liczbę stron.",
        busy,
    )
    return (
        qa,
        quality,
        values["color"],
        values["select"],
        None if page == AUTO else page,
        thumbs,
        values["back_text"],
        values["spine_band"],
        template,
        title,
        badge_values,
        (halo, *badge_colors),
        title_layout,
        force,
    )


def _title_layout_options(
    kind: RedoKind, config: AppConfig, section: CoverInput, state: BookState, busy: bool
) -> tuple[str, str]:
    """Wyróżnienie frazy rodzaju w tytule i hasło (#159), z podglądem odcinków tytułu."""
    settings = config.settings.cover
    cover = state.manifest.cover
    saved = None if cover is None else cover.text_options
    style = section.title_style or settings.title_layout.type_style
    tagline = section.tagline if section.tagline is not None else settings.tagline
    if saved is not None and "title_style" in saved.model_fields_set:  # nie sprzed #159
        style, tagline = saved.title_style, saved.tagline
    style_key, tagline_key = kind.key("title_style"), kind.key("tagline")
    source = (str(state.path), style, tagline)
    came_from = kind.key("title_layout_from")
    if st.session_state.get(came_from) != source or style_key not in st.session_state:
        st.session_state[came_from] = source
        st.session_state[style_key] = style
        st.session_state[tagline_key] = tagline or ""
    st.session_state.setdefault(tagline_key, tagline or "")
    st.segmented_control(
        "Fraza rodzaju książki w tytule",
        list(TITLE_STYLE_LABELS),
        key=style_key,
        format_func=TITLE_STYLE_LABELS.__getitem__,
        required=True,
        help="Fraza „Coloring Book” w języku rynku wyróżniona na przodzie; słowa zostają w "
        "kolejności tytułu z metadanych, jak wymaga KDP.",
        disabled=busy,
    )
    chosen = str(st.session_state[style_key] or style)
    ideas = state.ideas
    if chosen != "none" and ideas is not None:
        phrase = config.markets.markets[state.manifest.input.market].terms.coloring_book
        parts = split_title(ideas.book.title, [phrase])
        if parts is None:
            st.caption(plain(f"Tytuł nie ma frazy „{phrase}”: zostanie bez wyróżnienia."))
        else:
            shown = " | ".join(p for p in (parts.before, f"[{parts.phrase}]", parts.after) if p)
            st.caption(plain(f"Odcinki tytułu: {shown}"))
    st.text_input(
        "Hasło po łuku u dołu (nieobowiązkowe)",
        key=tagline_key,
        max_chars=TAGLINE_MAX_CHARS,
        placeholder="np. An ABC Adventure",
        help="Tekst spoza tytułu: KDP może go zakwestionować.",
        disabled=busy,
    )
    return chosen, str(st.session_state[tagline_key]).strip()


def _badge_options(
    kind: RedoKind, section: CoverInput, settings: CoverSettings, state: BookState, busy: bool
) -> tuple[str, str, str, bool]:
    """Podtytuł albo plakietka z wiekiem (FR-31): tryb, napis, kształt i nowe grafiki."""
    starts = {
        "subtitle_mode": (SUBTITLE_MODES, section.subtitle_mode or settings.subtitle),
        "badge_label": (BADGE_LABELS, section.badge_label or settings.age_badge.label),
        "badge_shape": (BADGE_SHAPES, section.badge_shape or settings.age_badge.shape),
    }
    for name, (allowed, start) in starts.items():
        key = kind.key(name)
        if st.session_state.get(key) not in allowed:  # także pusty stan po zmianie karty
            st.session_state[key] = start
    mode_key = kind.key("subtitle_mode")
    st.segmented_control(
        "Podtytuł na przodzie",
        list(SUBTITLE_MODES),
        key=mode_key,
        format_func=SUBTITLE_MODES.__getitem__,
        required=True,
        help="Auto: plakietka z wiekiem, gdy podtytuł byłby nieczytelny w miniaturze Amazona. "
        "Plakietka zastępuje podtytuł; z małym podtytułem ten zostaje na dole przodu. Bez "
        "podtytułu nie ma też plakietki, a tytuł może mieć trzy linie.",
        disabled=busy,
    )
    mode = str(st.session_state[mode_key])
    with st.container(horizontal=True):
        st.segmented_control(
            "Napis plakietki",
            list(BADGE_LABELS),
            key=kind.key("badge_label"),
            format_func=BADGE_LABELS.__getitem__,
            required=True,
            help="W języku rynku książki (terms.age_badge w config/markets.yaml).",
            disabled=busy or mode in ("text", "none"),
        )
        st.selectbox(
            "Kształt plakietki",
            list(BADGE_SHAPES),
            key=kind.key("badge_shape"),
            format_func=BADGE_SHAPES.__getitem__,
            disabled=busy or mode in ("text", "none"),
        )
    new_key = kind.key("new_images")
    st.session_state.setdefault(new_key, False)
    cover = state.manifest.cover
    if cover is not None and cover.status != "failed":
        st.checkbox(
            "Nowe grafiki z modelu",
            key=new_key,
            help="Bez tego zmiana samych napisów przodu (podtytuł, plakietka, kolory, otoczka) "
            "składa okładkę z zapisanych grafik, bez kosztu.",
            disabled=busy,
        )
    return (
        mode,
        str(st.session_state[kind.key("badge_label")]),
        str(st.session_state[kind.key("badge_shape")]),
        bool(st.session_state[new_key]),
    )


def cover_request(state: BookState, values: tuple[Any, ...]) -> CoverRequest:
    qa, quality, color, select, page, thumbs, back_text, spine_band, template, title = values[:10]
    (subtitle_mode, badge_label, badge_shape, new_images) = values[10]
    (title_halo, badge_fill, badge_text), (title_style, tagline), force = values[11:]
    cover = CoverInput(
        qa=qa,
        image_quality=quality,
        color=color,
        select_pages=select,
        page=page,
        thumbnails=list(thumbs) or None,
        back_text=back_text,
        spine_band=spine_band,
        title_color=title,
        title_halo=title_halo,
        title_style=title_style,
        tagline=tagline,
        badge_fill=badge_fill,
        badge_text=badge_text,
        subtitle_mode=subtitle_mode,
        badge_label=badge_label,
        badge_shape=badge_shape,
        new_images=new_images or None,
        template=str(Path(template).expanduser()) if template else None,
    )
    return CoverRequest(
        book=state.path,
        values=BookInput(cover=cover),
        force=bool(force) and state.manifest.published is not None,
        force_name=f"pole „{FORCE_LABEL}”",
    )


def cover_box(
    kind: RedoKind,
    state: BookState,
    heading: str,
    busy: bool,
    on_start: Callable[[], None] = lambda: None,
) -> None:
    """Ramka okładki: opcje, plan z kosztem i potwierdzenie."""
    plan_box(
        kind,
        state,
        heading,
        (),
        busy,
        options=lambda config: cover_options(kind, config, state, busy),
        request=lambda values: cover_request(state, values),
        plan=lambda config, req: cover_plan(config, req, NoteProgress()),
        help_text="Przód z pokolorowanej strony z tytułem, tył i grzbiet od modelu, cover.pdf "
        "w CMYK do KDP. Okładka powstaje od nowa przy każdym uruchomieniu.",
        on_start=on_start,
        confirm="zrób okładkę",
        allowed=lambda values: bool(values[-1]),
    )


def cover_summary(state: BookState) -> None:
    """Stan obecnej okładki: strony, wybór i QA."""
    cover = state.manifest.cover
    if cover is None:
        return
    how = {"manual": "wybrane ręcznie", "default": "domyślne", "vision": "wybrał model z wizją"}
    text = plain(
        f"Przód: {cover.front_page}, miniatury: {', '.join(cover.thumbnails)} "
        f"({how[cover.selection]})"
    )
    st.markdown(f"{badge(COVER_STATUS[cover.status])} {text}")
    if cover.selection_info is not None and cover.selection_info.reason:
        st.caption(plain(f"Model z wizją: {cover.selection_info.reason}"))
    if cover.qa is not None and not cover.qa.passed:
        st.warning(plain(f"QA okładki: {cover.qa.summary()}"))
    if cover.error is not None:
        st.error(plain(cover.error))


def _swatch(rgb: tuple[int, int, int], label: str) -> str:
    """Próbka koloru w HTML; tekst to tylko liczby z manifestu (kolor i udział)."""
    return (
        '<span style="display:inline-flex;align-items:center;gap:.35em;margin-right:1em">'
        f'<span style="width:1.4em;height:1.4em;border:1px solid #888;border-radius:3px;'
        f'background:{hex_color(rgb)}"></span>{label}</span>'
    )


def _thumbnail(state: BookState, cover: CoverInfo) -> None:
    """Miniaturka przodu w prawdziwym rozmiarze i 2×, bez skalowania przez przeglądarkę."""
    path = state.file(cover.files.thumb if cover.files is not None else None)
    if path is None:
        return
    try:
        data = path.read_bytes()
        with Image.open(path) as img:
            width = img.width
    except OSError as e:
        st.error(plain(f"nie można odczytać {path.name}: {e}"))
        return
    with st.container(key=THUMB_KEY, horizontal=True, vertical_alignment="bottom"):
        st.image(data, width=width, caption=f"{width} px")
        st.image(data, width=2 * width, caption="2×")
    st.caption("Tak okładka wygląda w wynikach wyszukiwania Amazona.")


def _title_and_palette(cover: CoverInfo, settings_min: float, max_colors: int) -> None:
    if cover.title_width is not None:
        text = f"Tytuł zajmuje {cover.title_width:.0%} szerokości przodu."
        if cover.title_width < settings_min:
            st.warning(plain(f"{text} Zalecane co najmniej {settings_min:.0%}."))
        else:
            st.caption(plain(text))
    colors = cover.title_colors
    if colors is not None:
        origin = COLOR_SOURCES[colors.source]
        st.html(
            f"<div>Kolory tytułu ({origin}): "
            + _swatch(colors.title, f"tytuł {hex_color(colors.title)}")
            + _swatch(colors.subtitle, f"podtytuł {hex_color(colors.subtitle)}")
            + "</div>"
        )
    if cover.palette:
        with st.container(key=PALETTE_KEY):
            swatches = "".join(
                _swatch(c.rgb, f"{hex_color(c.rgb)} {c.share:.0%}") for c in cover.palette
            )
            st.html(f"<div>Paleta przodu ({len(cover.palette)}): {swatches}</div>")
            if len(cover.palette) > max_colors:
                st.warning(
                    f"Przód ma {len(cover.palette)} głównych kolorów (zalecane 3–{max_colors}): "
                    "w miniaturze może wyglądać na przeładowany."
                )


def cover_details(state: BookState) -> None:
    """Okładka pod miniaturkę (UI-7a): miniaturka, szerokość tytułu, jego kolory i paleta."""
    cover = state.manifest.cover
    if cover is None or cover.status == "failed":
        return
    try:
        settings = read_config().settings.cover
    except DataError:  # błąd konfiguracji pokazuje ramka okładki; tu progi domyślne
        settings = CoverSettings()
    _thumbnail(state, cover)
    _title_and_palette(cover, settings.title_width_min, settings.palette_max_colors)
    _subtitle_line(cover, settings.thumbnail_min_text_px)


def _subtitle_line(cover: CoverInfo, min_px: float) -> None:
    """Podtytuł albo plakietka z wiekiem (FR-31) i ich litery w miniaturze."""
    if cover.subtitle_mode is None:
        return
    parts = [f"Podtytuł: {SUBTITLE_MODES.get(cover.subtitle_mode, cover.subtitle_mode)}"]
    if cover.subtitle_thumb_px is not None:
        parts.append(f"litery podtytułu w miniaturze {cover.subtitle_thumb_px:.1f} px")
    badge_info = cover.age_badge
    if badge_info is not None:
        parts.append(
            f"plakietka „{' '.join(badge_info.lines)}” "
            f"({BADGE_SHAPES.get(badge_info.shape, badge_info.shape)}, "
            f"litery w miniaturze {badge_info.thumb_px:.1f} px)"
        )
    sizes = [cover.subtitle_thumb_px, None if badge_info is None else badge_info.thumb_px]
    small = [px for px in sizes if px is not None and px < min_px]
    note = f" Poniżej {min_px:g} px trudno to przeczytać w wynikach Amazona." if small else ""
    with st.container(key=SUBTITLE_KEY):
        st.caption(plain("; ".join(parts) + "." + note))
