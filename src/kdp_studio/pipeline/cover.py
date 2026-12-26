"""FR-15: układ okładki paperback — przód, tył z miniaturami, grzbiet i podgląd stref.

Wszystkie elementy rozmieszcza program, więc kontrola rozmieszczenia to asercja: tytuł,
podtytuł i grafika przodu w strefie `key_margin_in` przodu, miniatury w strefie tyłu
i poza polem kodu kreskowego, tekst grzbietu w strefie bezpiecznej grzbietu.

Przód: szkic z czarno-białą grafiką wybranej strony w dolnej części i pustym pasem u góry.
Etap 2: model koloruje szkic (`colorize`), program nakłada na kolor ostre kontury 300 DPI,
jeśli kontury modelu się zgadzają, a na końcu wpisuje tytuł (wypełnienie w kolorze, obrys
czarny K100) i sprawdza jego czytelność w miniaturze. Tytuł zajmuje `title_width` szerokości
przodu, a jego kolor pochodzi z palety pokolorowanego przodu (`title_color: palette`, #135).
Bez `colorize` przód zostaje szkicem na białym tle. Etap 3: tło tyłu i grzbietu z modelu
(`paint_back`, przód jako referencja) i opcjonalny opis na tyle (`back_text`) nad miniaturami.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import combinations, pairwise
from pathlib import Path
from typing import Literal

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from kdp_studio.config import (
    TITLE_COLOR_MODES,
    BadgeCorner,
    BadgeShape,
    CoverSettings,
    SubtitleMode,
    TitleStyle,
    parse_color,
)
from kdp_studio.pipeline.age_badge import box_size, shape_mask, text_center
from kdp_studio.pipeline.cover_band import (
    RGB,
    PaletteColor,
    PrintDelta,
    SpineBand,
    TitleColors,
    choose_title_colors,
    config_title_colors,
    main_palette,
    manual_title_colors,
    sample_pixels,
)
from kdp_studio.pipeline.cover_colors import band_colors, hex_color, to_lab
from kdp_studio.pipeline.cover_geometry import CoverGeometry, RectPx
from kdp_studio.pipeline.cover_title import (
    NOTCH,
    TitleParts,
    arch,
    parts_problems,
    ribbon_mask,
    split_title,
)
from kdp_studio.pipeline.fonts import load_font
from kdp_studio.pipeline.registration import ecc_affine, warp_back

WHITE = 255
BLACK = 0
POINTS_PER_INCH = 72
GAP_IN = 0.15  # odstęp między elementami (tytuł/grafika, miniatury, nad polem kodu)
THREE_LINES_GAIN = 1.05  # trzecia linia tytułu tylko dla wyraźnie większych liter
MIN_TITLE_SCALE = 0.35  # tytuł nie mniejszy niż 35% rozmiaru z konfiguracji
CONTOUR_DARK = 110  # piksel obrazu modelu ciemniejszy niż to liczy się jako kontur
CONTOUR_CHECK_PX = 800  # szerokość, przy której porównuje się kontury
CONTOUR_BLUR_PX = 3.0  # rozmycie masek konturów przed dopasowaniem przodu (przy CONTOUR_CHECK_PX)
TITLE_BACKGROUND_BANDS = 3  # tło pasa tytułu: mediany tylu pasów poziomych (gradient nieba)
RIBBON_PADDING = 0.3  # margines nad i pod napisem wstążki (względem wysokości liter)
TAGLINE_SCALE = 0.3  # hasło względem rozmiaru odniesienia title_font_pt
TAGLINE_RISE = 0.06  # wysokość łuku hasła względem jego szerokości


class CoverError(Exception):
    """Okładki nie da się złożyć (np. tytuł się nie mieści); kod wyjścia 1."""


@dataclass
class CoverLayers:
    """Warstwy okładki w pikselach 300 DPI (patrz `pipeline/cmyk.py`)."""

    color: Image.Image  # RGB, przez profil ICC
    black: Image.Image  # L, 0 = czerń K100
    paper: Image.Image  # L, 0 = sam papier K0

    @classmethod
    def blank(cls, size: tuple[int, int]) -> CoverLayers:
        return cls(
            color=Image.new("RGB", size, (255, 255, 255)),
            black=Image.new("L", size, WHITE),
            paper=Image.new("L", size, WHITE),
        )


@dataclass(frozen=True)
class TitleLayout:
    """Tytuł podzielony na odcinki i sposób wyróżnienia frazy (manifest `cover.title_layout`)."""

    style: TitleStyle
    parts: TitleParts
    position: Literal["band", "bottom"]
    fill: RGB
    text: RGB


@dataclass
class CoverBuild:
    layers: CoverLayers
    placements: dict[str, RectPx] = field(default_factory=dict)  # element → prostokąt
    spine_text: bool = False
    warnings: list[str] = field(default_factory=list)
    colorized: bool = False  # przód pokolorowany przez model (etap 2)
    contour_match: float | None = None  # zgodność konturów modelu ze szkicem
    contours_overlay: bool = True  # nałożono ostre kontury 300 DPI
    register_cc: float | None = None  # przód z modelu dopasowany do szkicu (zgodność ECC)
    title_thumb_px: float = 0.0  # wysokość liter tytułu w miniaturze thumbnail_check_px
    title_contrast: float = 0.0  # kontrast WCAG tytułu z tłem
    back_painted: bool = False  # tło tyłu i grzbietu z modelu (etap 3)
    back_text: bool = False  # opis z metadanych na tyle
    spine_band: SpineBand | None = None  # pas na grzbiecie zamiast wygładzonego styku
    spine_contrast: float | None = None  # kontrast WCAG tekstu grzbietu z pasem
    palette: list[PaletteColor] = field(default_factory=list)  # główne kolory przodu (#135)
    title_colors: TitleColors | None = None  # wypełnienie tytułu i podtytułu
    title_layout: TitleLayout | None = None  # tytuł z wyróżnioną frazą rodzaju (#159)
    tagline: str | None = None
    title_width: float = 0.0  # szerokość tytułu względem szerokości przodu (#135)
    subtitle_mode: SubtitleMode | None = None  # użyty tryb (FR-31): text, badge, …
    subtitle_thumb_px: float | None = None  # litery podtytułu w miniaturze; None: bez podtytułu
    age_badge: AgeBadge | None = None
    notes: list[str] = field(default_factory=list)  # informacje dla wyniku kroku (nie ostrzeżenia)
    badge_possible: bool = False  # książka ma plakietkę z wiekiem (nie dla dorosłych)


# --- Pomocnicze ----------------------------------------------------------------------------


def _inside(inner: RectPx, outer: RectPx) -> bool:
    return (
        inner[0] >= outer[0]
        and inner[1] >= outer[1]
        and inner[2] <= outer[2]
        and inner[3] <= outer[3]
    )


def _overlaps(a: RectPx, b: RectPx) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def fit(size: tuple[int, int], rect: RectPx) -> RectPx:
    """Prostokąt o proporcjach `size` wpasowany w `rect` i wyśrodkowany."""
    width, height = size
    left, top, right, bottom = rect
    scale = min((right - left) / width, (bottom - top) / height)
    w, h = max(1, round(width * scale)), max(1, round(height * scale))
    x = left + (right - left - w) // 2
    y = top + (bottom - top - h) // 2
    return x, y, x + w, y + h


def art_bbox(page: Image.Image) -> tuple[int, int, int, int]:
    """Prostokąt z czarnymi pikselami strony (grafika bez białych marginesów)."""
    pixels = np.asarray(page.convert("L")) < 128
    ys, xs = np.nonzero(pixels)
    if xs.size == 0:
        raise CoverError("strona nie ma czarnych pikseli")
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def line_width_px(page: Image.Image) -> float:
    """Typowa grubość konturów strony w pikselach: mediana grzbietów transformaty odległości."""
    black = (np.asarray(page.convert("L")) < 128).astype(np.uint8)
    if not black.any():
        return 1.0
    dist = cv2.distanceTransform(black, cv2.DIST_L2, 3)
    ridge = (dist >= cv2.dilate(dist, np.ones((3, 3), np.uint8))) & (dist > 0)
    return float(np.median(dist[ridge]) * 2) if ridge.any() else 1.0


def _paste_line_art(layers: CoverLayers, art: Image.Image, rect: RectPx) -> None:
    """Czarno-biała grafika przeskalowana do `rect`; czarne piksele trafiają do warstwy K100."""
    left, top, right, bottom = rect
    scaled = art.convert("L").resize((right - left, bottom - top), Image.Resampling.LANCZOS)
    ink = scaled.point(lambda v: BLACK if v < 128 else WHITE, mode="L")
    region = layers.black.crop(rect)
    layers.black.paste(Image.fromarray(np.minimum(np.asarray(region), np.asarray(ink))), rect[:2])


def _text_mask(text: str, font: ImageFont.FreeTypeFont, spacing: int = 0) -> Image.Image:
    """Napis jako maska L (0 = tusz) przycięta do liter. `spacing`: dodatkowe px między
    literami (pozycje z `getlength()` początku napisu, więc pary kerningu zostają)."""
    x0, y0, x1, y1 = font.getbbox(text)
    if not spacing or len(text) < 2:
        mask = Image.new("L", (max(1, round(x1 - x0)), max(1, round(y1 - y0))), WHITE)
        draw = ImageDraw.Draw(mask)
        draw.fontmode = "1"
        draw.text((-x0, -y0), text, font=font, fill=BLACK)
        return mask
    width = round(x1 - x0 + spacing * (len(text) - 1) + font.size)
    wide = Image.new("L", (max(1, width), max(1, round(y1 - y0))), WHITE)
    draw = ImageDraw.Draw(wide)
    draw.fontmode = "1"
    for index, char in enumerate(text):
        x = -x0 + font.getlength(text[:index]) + spacing * index
        draw.text((x, -y0), char, font=font, fill=BLACK)
    ink = np.flatnonzero((np.asarray(wide) == BLACK).any(axis=0))
    if not ink.size:
        return wide
    return wide.crop((int(ink[0]), 0, int(ink[-1]) + 1, wide.height))


def _paste_mask(layers: CoverLayers, mask: Image.Image, origin: tuple[int, int]) -> RectPx:
    x, y = origin
    rect = (x, y, x + mask.width, y + mask.height)
    region = np.asarray(layers.black.crop(rect))
    layers.black.paste(Image.fromarray(np.minimum(region, np.asarray(mask))), (x, y))
    return rect


# --- Przód ---------------------------------------------------------------------------------


def _fit_font(
    settings: CoverSettings, text: str, size: int, max_width: int
) -> ImageFont.FreeTypeFont:
    """Czcionka `size`, zmniejszona tak, żeby napis miał najwyżej `max_width` px. Szerokość nie
    rośnie liniowo z rozmiarem (hinting), więc po przeskalowaniu zmniejsza jeszcze po punkcie."""

    def width(font: ImageFont.FreeTypeFont) -> float:
        x0, _, x1, _ = font.getbbox(text)
        return x1 - x0

    font = load_font(settings.title_font_path, size, settings.title_font_variation)
    if width(font) > max_width:
        size = max(1, int(size * max_width / width(font)))
        font = load_font(settings.title_font_path, size, settings.title_font_variation)
        while size > 1 and width(font) > max_width:
            size -= 1
            font = load_font(settings.title_font_path, size, settings.title_font_variation)
    return font


def _fit_width(settings: CoverSettings, text: str, max_width: int) -> ImageFont.FreeTypeFont:
    """Największa czcionka, w której napis ma najwyżej `max_width` px (w obie strony)."""
    reference = load_font(settings.title_font_path, 100, settings.title_font_variation)
    x0, _, x1, _ = reference.getbbox(text)
    start = max(1, math.ceil(100 * max_width / max(1.0, x1 - x0)) + 2)
    return _fit_font(settings, text, start, max_width)


def _title_lines(
    settings: CoverSettings,
    title: str,
    max_width: int,
    max_height: int,
    extra: float,
    three: bool = False,
) -> list[tuple[str, ImageFont.FreeTypeFont]]:
    """Tytuł w jednej linii albo w dwóch (podział przy spacji), najszersza linia na
    `max_width`. Wygrywa układ z największymi literami po zmieszczeniu w `max_height` (wysokość
    pasa; `extra`: wysokość reszty bloku względem rozmiaru liter, np. podtytuł i odstępy).
    Jedna linia zostaje, dopóki jej litery mają co najmniej 70% wielkości najlepszego podziału;
    podział po dwukropku dostaje lekką premię, bo czyta się naturalnie. `three`: trzy linie,
    gdy dają litery większe o co najmniej `THREE_LINES_GAIN` niż dwie."""

    def letters(lines: list[tuple[str, ImageFont.FreeTypeFont]]) -> float:
        size = float(lines[0][1].size)
        heights = sum(f.getbbox(t)[3] - f.getbbox(t)[1] for t, f in lines)
        height = heights + size * (0.1 * (len(lines) - 1) + extra)
        return size * min(1.0, max_height / height) if height > 0 else size

    one = [(title, _fit_width(settings, title, max_width))]
    words = title.split()
    best: list[tuple[str, ImageFont.FreeTypeFont]] = []
    best_size = 0.0
    colon = next((i + 1 for i, w in enumerate(words[:-1]) if w.endswith(":")), None)

    def split(count: int) -> tuple[list[tuple[str, ImageFont.FreeTypeFont]], float]:
        found_lines: list[tuple[str, ImageFont.FreeTypeFont]] = []
        found_size = 0.0
        for cuts in combinations(range(1, len(words)), count - 1):
            edges = [0, *cuts, len(words)]
            parts = [" ".join(words[a:b]) for a, b in pairwise(edges)]
            size = int(min(_fit_width(settings, part, max_width).size for part in parts))
            uniform = load_font(settings.title_font_path, size, settings.title_font_variation)
            lines = [(part, uniform) for part in parts]
            found = letters(lines) * (1.15 if colon in cuts else 1.0)
            if found > found_size:
                found_lines, found_size = lines, found
        return found_lines, found_size

    best, best_size = split(2)
    if not best or letters(one) >= 0.7 * best_size:
        best = one
    if three:
        longer, _ = split(3)
        if longer and letters(longer) >= THREE_LINES_GAIN * letters(best):
            return longer
    return best


def place_front_art(
    layers: CoverLayers, geometry: CoverGeometry, settings: CoverSettings, page: Image.Image
) -> RectPx:
    """Grafika wybranej strony w strefie przodu pod pasem tytułu (czarne kontury K100)."""
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    gap = round(GAP_IN * geometry.dpi)
    art = page.convert("L").crop(art_bbox(page))
    rect = fit(art.size, (left, band + gap, right, bottom))
    _paste_line_art(layers, art, rect)
    return rect


@dataclass(frozen=True)
class _Text:
    ink: np.ndarray  # True = litera
    outline: np.ndarray  # True = litera albo obrys
    letter_height: int  # wysokość liter bez obrysu (kontrola czytelności)
    halo: np.ndarray | None = None  # True = litera, obrys albo biała otoczka wokół obrysu


def _dilated(mask: np.ndarray, radius: int) -> np.ndarray:
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    return np.asarray(cv2.dilate(mask.astype(np.uint8), kernel) > 0)


def _outlined(
    text: str, font: ImageFont.FreeTypeFont, radius: int, halo: int = 0, spacing: int = 0
) -> _Text:
    """Litery z czarnym obrysem `radius` px i opcjonalną białą otoczką `halo` px wokół niego;
    maski mają margines na obrys i otoczkę. `spacing`: dodatkowe px między literami."""
    mask = _text_mask(text, font, spacing)
    ink = np.pad(np.asarray(mask) == BLACK, radius + halo)
    outline = _dilated(ink, radius) if radius else ink
    ring = _dilated(outline, halo) if halo else None
    return _Text(ink=ink, outline=outline, letter_height=mask.height, halo=ring)


def _resized(text: _Text, scale: float) -> _Text:
    """Maski zmniejszone `scale` razy. Wymiary w dół (floor): zaokrąglenie w górę sumuje się
    po liniach i tytuł wystawał o piksel ponad pas, czyli poza strefę bezpieczną."""

    def shrink(mask: np.ndarray) -> np.ndarray:
        h, w = mask.shape
        size = (max(1, math.floor(w * scale)), max(1, math.floor(h * scale)))
        return np.asarray(
            cv2.resize(mask.astype(np.uint8), size, interpolation=cv2.INTER_NEAREST) > 0
        )

    return _Text(
        shrink(text.ink),
        shrink(text.outline),
        max(1, round(text.letter_height * scale)),
        None if text.halo is None else shrink(text.halo),
    )


def _paste_text(
    layers: CoverLayers, text: _Text, origin: tuple[int, int], fill: tuple[int, int, int]
) -> RectPx:
    """Obrys do warstwy K100, wnętrze liter w kolorze `fill` do warstwy koloru, otoczka
    (jeśli jest) jako sam papier: biała, bez farby i bez konturów grafiki pod nią."""
    x, y = origin
    h, w = text.outline.shape
    rect = (x, y, x + w, y + h)
    if text.halo is not None:
        ring = text.halo & ~text.outline
        paper = np.asarray(layers.paper.crop(rect)).copy()
        paper[ring] = BLACK  # 0 = sam papier K0
        layers.paper.paste(Image.fromarray(paper), (x, y))
        under = np.asarray(layers.color.crop(rect)).copy()
        under[ring] = (255, 255, 255)
        layers.color.paste(Image.fromarray(under), (x, y))
    black = np.asarray(layers.black.crop(rect)).copy()
    if text.halo is not None:
        black[text.halo] = WHITE
    black[text.outline] = BLACK
    black[text.ink] = WHITE
    layers.black.paste(Image.fromarray(black), (x, y))
    color = np.asarray(layers.color.crop(rect)).copy()
    color[text.ink] = fill
    layers.color.paste(Image.fromarray(color), (x, y))
    return rect


@dataclass(frozen=True)
class TitleInfo:
    placements: dict[str, RectPx]
    letter_height_px: int  # najmniejsza wysokość liter tytułu na okładce
    width_share: float  # szerokość tytułu (z obrysem) względem szerokości przodu po przycięciu
    subtitle_letter_height_px: int | None = None  # podtytuł na okładce; None: bez podtytułu
    subtitle_lines: int = 0  # linie podtytułu w rozmiarze nominalnym (FR-31)
    title_size: int = 0  # rozmiar czcionki tytułu (odniesienie małego podtytułu)
    theme_rect: RectPx | None = None  # linie tytułu tematycznego (kontrast i szerokość)
    fills: tuple[RGB, ...] = ()  # kolory liter w `theme_rect`


def _ribbon(
    settings: CoverSettings, layout: TitleLayout, size: int, width: int, radius: int
) -> _Text:
    """Wstążka albo pasek na całą szerokość `width` z frazą: `ink` to litery, `outline` cały
    kształt z obrysem, `halo` to samo (bez otoczki); kolor i obrysy nakłada `_paste_ribbon()`."""
    notched = layout.style == "ribbon"
    text_radius = max(1, round(radius * 0.6))
    target = max(1, round(size * settings.title_layout.phrase_scale))
    text = layout.parts.phrase
    while True:
        font = load_font(settings.title_font_path, target, settings.title_font_variation)
        spacing = 2 * text_radius + round(settings.age_badge.letter_spacing * target)
        letters = _outlined(text, font, text_radius, spacing=spacing)
        height = round(letters.letter_height * (1 + 2 * RIBBON_PADDING))
        room = width - 2 * radius - (round(3 * NOTCH * height) if notched else 0)
        if letters.outline.shape[1] <= room or target <= 1:
            break
        target = max(1, min(target - 1, int(target * room / letters.outline.shape[1])))
    shape = ribbon_mask((width - 2 * radius, height), notched)
    body = np.pad(shape, radius)
    outline = _dilated(body, radius) if radius else body
    ink = np.zeros_like(outline)
    inner = np.zeros_like(outline)
    h, w = letters.outline.shape
    h = min(h, outline.shape[0])
    y, x = (outline.shape[0] - h) // 2, (outline.shape[1] - w) // 2
    ink[y : y + h, x : x + w] = letters.ink[:h]
    inner[y : y + h, x : x + w] = letters.outline[:h]
    ring = (outline & ~body) | (inner & ~ink)
    return _Text(ink=ink, outline=outline, letter_height=letters.letter_height, halo=ring)


def _paste_ribbon(
    layers: CoverLayers, ribbon: _Text, origin: tuple[int, int], layout: TitleLayout
) -> RectPx:
    x, y = origin
    h, w = ribbon.outline.shape
    rect = (x, y, x + w, y + h)
    assert ribbon.halo is not None
    color = np.asarray(layers.color.crop(rect)).copy()
    black = np.asarray(layers.black.crop(rect)).copy()
    paper = np.asarray(layers.paper.crop(rect)).copy()
    color[ribbon.outline] = layout.fill
    color[ribbon.ink] = layout.text
    black[ribbon.outline] = WHITE
    black[ribbon.halo] = BLACK
    paper[ribbon.outline] = WHITE
    layers.color.paste(Image.fromarray(color), (x, y))
    layers.black.paste(Image.fromarray(black), (x, y))
    layers.paper.paste(Image.fromarray(paper), (x, y))
    return rect


@dataclass(frozen=True)
class _Line:
    text: _Text
    role: Literal["theme", "phrase", "rest"]  # tytuł tematyczny, fraza rodzaju, reszta


@dataclass(frozen=True)
class _TitleBlocks:
    lines: list[_Line]
    sub_text: _Text | None
    line_gap: int
    size: int  # rozmiar czcionki tytułu przed zmniejszeniem do pasa
    sub_lines: int  # linie podtytułu w rozmiarze nominalnym przy szerokości przodu

    @property
    def height(self) -> int:
        height = sum(line.text.outline.shape[0] for line in self.lines)
        height += self.line_gap * (len(self.lines) - 1)
        if self.sub_text is not None:
            height += self.line_gap * 2 + self.sub_text.outline.shape[0]
        return int(height)


def _title_blocks(
    geometry: CoverGeometry,
    settings: CoverSettings,
    title: str,
    subtitle: str,
    layout: TitleLayout | None = None,
    lower: int | None = None,
) -> _TitleBlocks:
    """Napisy tytułu i podtytułu w rozmiarze, w jakim trafią do pasa tytułu (bez rysowania).

    Z `layout` największy jest tytuł tematyczny, a fraza rodzaju i reszta są mniejsze
    (`phrase_scale`), w kolejności tytułu; fraza z `position: bottom` nie należy do pasa.

    `lower` (tryb `none`): dolna granica tytułu poniżej pasa, góra grafiki; wtedy tytuł może
    mieć trzy linie."""
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    if lower is not None:
        band = max(band, lower)
    width = right - left
    trim_width = round(geometry.trim_in[0] * geometry.dpi)
    reference = round(settings.title_font_pt / POINTS_PER_INCH * geometry.dpi)
    radius = round(settings.title_outline_pt / POINTS_PER_INCH * geometry.dpi)
    halo = title_halo_px(geometry, settings)
    max_width = min(width, round(trim_width * settings.title_width)) - 2 * (radius + halo)
    extra = 0.3 + settings.subtitle_scale * 1.3 if subtitle else 0.0  # odstępy i podtytuł
    theme, rest = title, ""
    if layout is not None:
        parts = layout.parts
        theme, rest = parts.before or parts.after, parts.after if parts.before else ""
        if layout.position == "band":
            extra += settings.title_layout.phrase_scale * (1.8 if rest == "" else 3.0)
    fitted = _title_lines(
        settings, theme, max(1, max_width), band - top, extra, three=lower is not None
    )
    size = int(fitted[0][1].size)
    if size < reference * MIN_TITLE_SCALE:
        raise CoverError("tytuł nie mieści się na przodzie okładki (za długi)")
    lines = [_Line(_outlined(line, font, radius, halo), "theme") for line, font in fitted]
    if layout is not None:
        small = max(1, round(size * settings.title_layout.phrase_scale))
        if layout.position == "band":
            if layout.style == "color":
                font = _fit_font(settings, layout.parts.phrase, small, max(1, max_width))
                phrase = _outlined(layout.parts.phrase, font, radius, halo)
            else:
                phrase = _ribbon(settings, layout, size, width, max(1, radius))
            lines.insert(len(lines) if layout.parts.before else 0, _Line(phrase, "phrase"))
        if rest:
            font = _fit_font(settings, rest, small, max(1, max_width))
            lines.append(_Line(_outlined(rest, font, radius, halo), "rest"))
    sub_text = None
    sub_lines = 0
    if subtitle:
        sub_radius = max(1, round(radius * settings.subtitle_scale))
        sub_halo = round(halo * settings.subtitle_scale)
        # Od większego z rozmiarów: długi tytuł maleje do title_width, a podtytuł nie musi.
        sub_size = round(max(size, reference) * settings.subtitle_scale)
        nominal = load_font(settings.title_font_path, sub_size, settings.title_font_variation)
        room = width - 2 * (sub_radius + sub_halo)
        wrapped = wrap_words(subtitle.split(), nominal, room)
        sub_lines = len(wrapped) if wrapped is not None else len(subtitle.split())
        sub_font = _fit_font(settings, subtitle, sub_size, room)
        sub_text = _outlined(subtitle, sub_font, sub_radius, sub_halo)
    blocks = _TitleBlocks(lines, sub_text, round(0.1 * size), size, sub_lines)

    scale = min(1.0, (band - top) / blocks.height)
    if scale < 1.0:  # pas za niski: zmniejsz wszystko proporcjonalnie
        blocks = _TitleBlocks(
            [_Line(_resized(line.text, scale), line.role) for line in lines],
            _resized(sub_text, scale) if sub_text is not None else None,
            math.floor(blocks.line_gap * scale),
            size,
            sub_lines,
        )
    return blocks


def subtitle_fit(
    geometry: CoverGeometry,
    settings: CoverSettings,
    title: str,
    subtitle: str,
    layout: TitleLayout | None = None,
) -> tuple[float, int]:
    """Podtytuł z trybu `text` (FR-31): wysokość liter w miniaturze `thumbnail_check_px`
    i liczba linii, których potrzebuje w rozmiarze nominalnym."""
    if layout is not None:
        layout = replace(layout, position="band")  # z podtytułem w pasie fraza też tam jest
    blocks = _title_blocks(geometry, settings, title, subtitle, layout)
    assert blocks.sub_text is not None
    return blocks.sub_text.letter_height * thumbnail_scale(geometry, settings), blocks.sub_lines


def title_halo_px(geometry: CoverGeometry, settings: CoverSettings) -> int:
    """Szerokość białej otoczki liter tytułu w px (0 bez `title_halo`)."""
    if not settings.title_halo:
        return 0
    return max(1, round(settings.title_halo_pt / POINTS_PER_INCH * geometry.dpi))


def thumbnail_scale(geometry: CoverGeometry, settings: CoverSettings) -> float:
    """Ile razy przód zmniejsza się w miniaturze wyników Amazona."""
    left, _, right, _ = geometry.px(geometry.front_panel)
    return settings.thumbnail_check_px / (right - left)


def _union(rects: list[RectPx]) -> RectPx:
    return (
        min(r[0] for r in rects),
        min(r[1] for r in rects),
        max(r[2] for r in rects),
        max(r[3] for r in rects),
    )


def place_titles(
    layers: CoverLayers,
    geometry: CoverGeometry,
    settings: CoverSettings,
    title: str,
    subtitle: str,
    fills: tuple[RGB, RGB] | None = None,
    layout: TitleLayout | None = None,
    alternate: bool = False,
    lower: int | None = None,
) -> TitleInfo:
    """Tytuł i podtytuł w pasie u góry przodu: wypełnienie `fills` (domyślnie `title_fill_rgb`
    i `subtitle_fill_rgb`), obrys czarny K100. `alternate`: linie tytułu na zmianę w obu
    kolorach. `layout` (#159): wyróżniona fraza rodzaju, wstążka albo osobna linia.

    Najszersza linia tytułu zajmuje `title_width` szerokości przodu po przycięciu (#135):
    krótki tytuł rośnie, długi maleje albo dzieli się na dwie linie. Granicą jest wysokość
    pasa tytułu: gdy blok się nie mieści, wszystko maleje proporcjonalnie. `lower` (tryb
    `none`, FR-31): tytuł może zejść poniżej pasa, do góry grafiki, i mieć trzy linie."""
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    width = right - left
    trim_width = round(geometry.trim_in[0] * geometry.dpi)
    blocks = _title_blocks(geometry, settings, title, subtitle, layout, lower)
    sub_text, line_gap = blocks.sub_text, blocks.line_gap

    placements: dict[str, RectPx] = {}
    y = top + max(0, band - top - blocks.height) // 2
    rects, theme_rects = [], []
    title_fill, subtitle_fill = fills or (settings.title_fill_rgb, settings.subtitle_fill_rgb)
    cycle = (title_fill, subtitle_fill) if alternate else (title_fill,)
    themed = 0
    for line in blocks.lines:
        text = line.text
        x = left + (width - text.outline.shape[1]) // 2
        if line.role == "phrase":
            assert layout is not None
            placements["title_phrase"] = (
                _paste_text(layers, text, (x, y), layout.fill)
                if layout.style == "color"
                else _paste_ribbon(layers, text, (x, y), layout)
            )
        else:
            fill = title_fill
            if line.role == "theme":
                fill = cycle[themed % len(cycle)]
                themed += 1
            rect = _paste_text(layers, text, (x, y), fill)
            rects.append(rect)
            if line.role == "theme":
                theme_rects.append(rect)
        y += text.outline.shape[0] + line_gap
    placements["title"] = _union(rects)
    if sub_text is not None:
        y += line_gap
        w = sub_text.outline.shape[1]
        placements["subtitle"] = _paste_text(
            layers, sub_text, (left + (width - w) // 2, y), subtitle_fill
        )
    theme = _union(theme_rects)
    return TitleInfo(
        placements=placements,
        letter_height_px=min(
            line.text.letter_height for line in blocks.lines if line.role == "theme"
        ),
        width_share=round((theme[2] - theme[0]) / trim_width, 3),
        subtitle_letter_height_px=None if sub_text is None else sub_text.letter_height,
        subtitle_lines=blocks.sub_lines,
        title_size=blocks.size,
        theme_rect=theme,
        fills=cycle,
    )


def place_bottom_phrase(
    layers: CoverLayers,
    geometry: CoverGeometry,
    settings: CoverSettings,
    layout: TitleLayout,
    title_size: int,
    lower: int,
) -> RectPx:
    """Wstążka albo pasek z frazą kończącą tytuł, dolną krawędzią na `lower`."""
    left, _, right, _ = geometry.px(geometry.key_front)
    radius = max(1, round(settings.title_outline_pt / POINTS_PER_INCH * geometry.dpi))
    ribbon = _ribbon(settings, layout, title_size, right - left, radius)
    h, w = ribbon.outline.shape
    return _paste_ribbon(layers, ribbon, (left + (right - left - w) // 2, lower - h), layout)


def place_tagline(
    layers: CoverLayers, geometry: CoverGeometry, settings: CoverSettings, tagline: str, fill: RGB
) -> RectPx:
    """Hasło (#159) po łuku przy dolnej krawędzi strefy przodu."""
    left, _, right, bottom = geometry.px(geometry.key_front)
    reference = round(settings.title_font_pt / POINTS_PER_INCH * geometry.dpi)
    radius = max(1, round(settings.title_outline_pt / POINTS_PER_INCH * geometry.dpi * 0.6))
    size = max(1, round(reference * TAGLINE_SCALE))
    font = _fit_font(settings, tagline, size, right - left - 2 * radius)
    flat = _outlined(tagline, font, radius, spacing=radius)
    rise = round(TAGLINE_RISE * flat.outline.shape[1])
    text = _Text(arch(flat.ink, rise), arch(flat.outline, rise), flat.letter_height)
    h, w = text.outline.shape
    return _paste_text(layers, text, (left + (right - left - w) // 2, bottom - h), fill)


def place_small_subtitle(
    layers: CoverLayers,
    geometry: CoverGeometry,
    settings: CoverSettings,
    subtitle: str,
    fill: RGB,
    title_size: int,
    lower: int | None = None,
) -> tuple[RectPx, int]:
    """FR-31 `badge_small_subtitle`: cały podtytuł w jednej linii przy dolnej krawędzi strefy
    przodu, w rozmiarze `subtitle_badge_scale` tytułu (prostokąt i wysokość liter)."""
    left, _, right, bottom = geometry.px(geometry.key_front)
    reference = round(settings.title_font_pt / POINTS_PER_INCH * geometry.dpi)
    radius = round(settings.title_outline_pt / POINTS_PER_INCH * geometry.dpi)
    sub_radius = max(1, round(radius * settings.subtitle_badge_scale))
    size = max(1, round(max(title_size, reference) * settings.subtitle_badge_scale))
    font = _fit_font(settings, subtitle, size, right - left - 2 * sub_radius)
    text = _outlined(subtitle, font, sub_radius)
    h, w = text.outline.shape
    lower = bottom if lower is None else lower
    rect = _paste_text(layers, text, (left + (right - left - w) // 2, lower - h), fill)
    return rect, text.letter_height


# --- Plakietka z wiekiem (FR-31) -------------------------------------------------------------


@dataclass(frozen=True)
class BadgeRequest:
    """Plakietka do narysowania: linie z rynku, kształt i ziarno plamy."""

    lines: tuple[str, str]
    shape: BadgeShape
    seed: int = 0
    corner: BadgeCorner | None = None  # --badge-corner; None: róg z najmniejszą liczbą krawędzi
    fill: RGB | None = None  # --badge-fill z kolorem; None: z palety przodu
    text: RGB | None = None  # --badge-text; None: cover.age_badge.text_rgb


@dataclass(frozen=True)
class AgeBadge:
    """Narysowana plakietka (manifest `cover.age_badge`)."""

    shape: BadgeShape
    corner: BadgeCorner
    lines: tuple[str, str]
    rect: RectPx
    fill: RGB
    text: RGB
    fill_source: str  # palette, config albo manual
    contrast: float  # kontrast WCAG tekstu z wypełnieniem
    background_delta_e: float  # różnica wypełnienia od tła pod plakietką
    letter_heights_px: tuple[int, int]  # wysokość liter obu linii na okładce
    thumb_px: float  # litery mniejszej linii w miniaturze
    seed: int


@dataclass(frozen=True)
class _BadgeLayout:
    texts: tuple[_Text, _Text]
    gap: int
    size: tuple[int, int]  # ramka kształtu
    pad: int  # miejsce na obrys wokół ramki
    mask: np.ndarray  # kształt w płótnie size + 2·pad
    ring: np.ndarray  # obrys K100


def _badge_layout(
    request: BadgeRequest,
    settings: CoverSettings,
    letter_px: float,
    max_box: tuple[int, int],
    dpi: int,
) -> _BadgeLayout:
    """Napisy i kształt tak duże, żeby mniejsza linia miała `letter_px` px liter, chyba że
    ramka przekroczyłaby `max_box`: wtedy wszystko maleje do niej."""
    badge = settings.age_badge
    radius = max(1, round(badge.outline_pt / POINTS_PER_INCH * dpi))
    text_radius = max(1, round(radius * 0.6))
    variation = badge_font_variation(settings)

    def build(height: float) -> tuple[tuple[_Text, _Text], int, tuple[int, int]]:
        texts = []
        for line, scale in zip(request.lines, (1.0, badge.range_scale), strict=True):
            probe = load_font(settings.title_font_path, 100, variation)
            measured = max(1, _text_mask(line, probe).height)
            size = max(1, math.ceil(100 * height * scale / measured))
            font = load_font(settings.title_font_path, size, variation)
            # Dwie grubości obrysu: obrysy sąsiednich liter się nie stykają, a do tego
            # letter_spacing rozmiaru czcionki, żeby litery w miniaturze się nie zlewały.
            spacing = 2 * text_radius + round(badge.letter_spacing * size)
            texts.append(_outlined(line, font, text_radius, spacing=spacing))
        first, second = texts
        gap = round(0.15 * first.outline.shape[0])
        width = max(first.outline.shape[1], second.outline.shape[1])
        tall = first.outline.shape[0] + gap + second.outline.shape[0]
        pad = badge.padding * tall
        box = box_size(request.shape, width + 2 * pad, tall + 2 * pad)
        return (first, second), gap, box

    texts, gap, box = build(letter_px)
    # Obrysy liter nie skalują się z rozmiarem, więc jedno zmniejszenie bywa za małe (niskie
    # miejsce nad wstążką, #159): powtarzaj, aż ramka się zmieści.
    for _ in range(8):
        shrink = min(1.0, (max_box[0] - 2 * radius) / box[0], (max_box[1] - 2 * radius) / box[1])
        if shrink >= 1.0:
            break
        letter_px *= max(0.1, shrink) * 0.98
        texts, gap, box = build(letter_px)
    mask = np.pad(shape_mask(request.shape, box, points=badge.points, seed=request.seed), radius)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    ring = (cv2.dilate(mask.astype(np.uint8), kernel) > 0) & ~mask
    return _BadgeLayout(texts, gap, box, radius, mask, np.asarray(ring))


def badge_font_variation(settings: CoverSettings) -> str | None:
    """Wariant czcionki napisu plakietki: `age_badge.font_variation` albo wariant tytułu."""
    variation = settings.age_badge.font_variation
    return settings.title_font_variation if variation is None else variation


def _corner_rect(corner: BadgeCorner, area: RectPx, size: tuple[int, int]) -> RectPx:
    x0, y0, x1, y1 = area
    w, h = size
    x = x1 - w if corner.endswith("right") else x0
    y = y0 if corner.startswith("top") else y1 - h
    return (x, y, x + w, y + h)


def _edge_density(layers: CoverLayers, rect: RectPx, mask: np.ndarray) -> float:
    """Udział krawędzi (Canny) pokolorowanego przodu pod kształtem plakietki."""
    gray = cv2.cvtColor(np.asarray(flatten(layers, rect)), cv2.COLOR_RGB2GRAY)
    edges = cv2.Canny(gray, 50, 150) > 0
    return float(edges[mask].mean()) if mask.any() else 0.0


def _chroma(rgb: RGB) -> float:
    lab = to_lab(np.array([rgb], dtype=np.float64))[0]
    return float(math.hypot(lab[1], lab[2]))


def _delta_e(first: RGB, second: np.ndarray) -> float:
    a = to_lab(np.array([first], dtype=np.float64))[0]
    b = to_lab(np.array([second], dtype=np.float64))[0]
    return float(np.linalg.norm(a - b))


def _badge_fill(
    build: CoverBuild,
    settings: CoverSettings,
    background: np.ndarray,
    print_delta: PrintDelta | None,
    text_rgb: RGB,
) -> tuple[RGB, str]:
    """Wypełnienie z palety (najpierw kolor tytułu, potem najbardziej nasycone): kontrast
    z tekstem ≥ `title_min_contrast`, różnica od tła pod plakietką ≥ `title_palette.min_delta_e`
    i stały w druku; bez kandydata `age_badge.fill_rgb`, a gdy ten jest jak tło, pierwszy
    inny z `age_badge.fallback_rgb`."""
    badge = settings.age_badge
    candidates: list[RGB] = []
    colors = build.title_colors
    if build.colorized and colors is not None and colors.source == "palette":
        candidates.append(colors.title)
    for color in sorted((c.rgb for c in build.palette), key=_chroma, reverse=True):
        if color not in candidates:
            candidates.append(color)
    text = np.array(text_rgb)
    fitting = [
        c
        for c in candidates
        if contrast_ratio(np.array(c), text) >= settings.title_min_contrast
        and _delta_e(c, background) >= settings.title_palette.min_delta_e
    ]
    if print_delta is not None and fitting:
        changes = print_delta(fitting)
        fitting = [
            c
            for c, change in zip(fitting, changes, strict=True)
            if change <= settings.cmyk.gamut_warn_delta_e
        ]
    if fitting:
        return fitting[0], "palette"
    fallback = [badge.fill_rgb, *badge.fallback_rgb]
    distinct = (
        c for c in fallback if _delta_e(c, background) >= settings.title_palette.min_delta_e
    )
    return next(distinct, badge.fill_rgb), "config"


def place_age_badge(
    build: CoverBuild,
    geometry: CoverGeometry,
    settings: CoverSettings,
    request: BadgeRequest,
    area: RectPx,
    print_delta: PrintDelta | None = None,
) -> AgeBadge:
    """Plakietka w rogu `area` (część przodu pod pasem tytułu): wskazanym w `request.corner`
    albo tym z najmniejszą gęstością krawędzi pod kształtem; kształt i litery w warstwie koloru,
    obrysy K100."""
    layers = build.layers
    badge = settings.age_badge
    scale = thumbnail_scale(geometry, settings)
    letter_px = max(badge.min_text_px, settings.thumbnail_min_text_px) / scale
    trim_width = round(geometry.trim_in[0] * geometry.dpi)
    area_w, area_h = area[2] - area[0], area[3] - area[1]
    max_box = (min(round(trim_width * badge.max_width), area_w), area_h)
    if min(max_box) <= 0:
        raise CoverError("na przodzie nie ma miejsca na plakietkę z wiekiem")
    layout = _badge_layout(request, settings, letter_px, max_box, geometry.dpi)
    canvas = (layout.mask.shape[1], layout.mask.shape[0])
    outline = layout.mask | layout.ring
    corner = request.corner
    if corner is None:
        scores = [
            (_edge_density(layers, _corner_rect(c, area, canvas), outline), index, c)
            for index, c in enumerate(badge.corners)
        ]
        _, _, corner = min(scores)
    rect = _corner_rect(corner, area, canvas)
    under = np.asarray(flatten(layers, rect))[outline]
    background = np.median(under, axis=0) if under.size else np.array([255.0, 255.0, 255.0])
    text_rgb = badge.text_rgb if request.text is None else request.text
    if request.fill is not None:
        fill, source = request.fill, "manual"
        build.warnings += _manual_badge_warnings(fill, text_rgb, background, settings)
    else:
        fill, source = _badge_fill(build, settings, background, print_delta, text_rgb)

    x, y = rect[:2]
    color = np.asarray(layers.color.crop(rect)).copy()
    black = np.asarray(layers.black.crop(rect)).copy()
    paper = np.asarray(layers.paper.crop(rect)).copy()
    color[layout.mask] = fill
    black[layout.mask] = WHITE
    black[layout.ring] = BLACK
    paper[outline] = WHITE
    layers.color.paste(Image.fromarray(color), (x, y))
    layers.black.paste(Image.fromarray(black), (x, y))
    layers.paper.paste(Image.fromarray(paper), (x, y))

    cx, cy = text_center(request.shape, layout.size)
    first, second = layout.texts
    tall = first.outline.shape[0] + layout.gap + second.outline.shape[0]
    top = round(y + layout.pad + cy - tall / 2)
    for text, offset in ((first, 0), (second, first.outline.shape[0] + layout.gap)):
        w = text.outline.shape[1]
        _paste_text(layers, text, (round(x + layout.pad + cx - w / 2), top + offset), text_rgb)
    heights = (first.letter_height, second.letter_height)
    return AgeBadge(
        shape=request.shape,
        corner=corner,
        lines=request.lines,
        rect=rect,
        fill=fill,
        text=text_rgb,
        fill_source=source,
        contrast=round(contrast_ratio(np.array(fill), np.array(text_rgb)), 2),
        background_delta_e=round(_delta_e(fill, background), 2),
        letter_heights_px=heights,
        thumb_px=round(min(heights) * scale, 1),
        seed=request.seed,
    )


def _manual_badge_warnings(
    fill: RGB, text: RGB, background: np.ndarray, settings: CoverSettings
) -> list[str]:
    """Kolory plakietki podane przez użytkownika wygrywają; słabe miejsca to ostrzeżenia."""
    warnings = []
    contrast = contrast_ratio(np.array(fill), np.array(text))
    if contrast < settings.title_min_contrast:
        warnings.append(
            f"plakietka z wiekiem: słaby kontrast napisu {hex_color(text)} z wypełnieniem "
            f"{hex_color(fill)} ({contrast:.1f}:1, zalecane ≥ {settings.title_min_contrast:g}:1); "
            "litery mają czarny obrys, sprawdź czytelność w cover/thumb.png"
        )
    delta = _delta_e(fill, background)
    if delta < settings.title_palette.min_delta_e:
        warnings.append(
            f"plakietka z wiekiem: wypełnienie {hex_color(fill)} podobne do grafiki pod nią "
            f"(ΔE {delta:.0f}, zalecane ≥ {settings.title_palette.min_delta_e:g}); kształt "
            "odcina od tła tylko czarny obrys"
        )
    return warnings


def _badge_area(
    geometry: CoverGeometry, settings: CoverSettings, bottom_limit: int | None
) -> RectPx:
    """Część strefy przodu pod pasem tytułu (i nad małym podtytułem)."""
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    gap = round(GAP_IN * geometry.dpi)
    lower = bottom if bottom_limit is None else bottom_limit - gap
    return (left, band + gap, right, lower)


def resolve_subtitle_mode(
    mode: SubtitleMode,
    badge: BadgeRequest | None,
    geometry: CoverGeometry,
    settings: CoverSettings,
    title: str,
    subtitle: str,
    layout: TitleLayout | None = None,
) -> tuple[SubtitleMode, list[str], list[str]]:
    """Tryb do narysowania, informacje i ostrzeżenia. `auto` mierzy podtytuł jak w trybie
    `text`: za małe litery w miniaturze albo za dużo linii to plakietka."""
    if not subtitle and mode in ("auto", "text", "badge_small_subtitle"):
        return ("badge" if badge is not None and mode != "text" else "text"), [], []
    if mode in ("text", "none"):
        return mode, [], []
    if badge is None:
        if mode == "auto":
            return "text", [], []
        return "text", [], ["książka nie ma plakietki z wiekiem (profil dla dorosłych): podtytuł"]
    if mode != "auto":
        return mode, [], []
    thumb, lines = subtitle_fit(geometry, settings, title, subtitle, layout)
    if thumb < settings.thumbnail_min_text_px or lines > settings.subtitle_max_lines:
        why = (
            f"litery {thumb:.1f} px w miniaturze"
            if thumb < settings.thumbnail_min_text_px
            else f"{lines} linie"
        )
        return "badge", [f"Podtytuł nieczytelny w miniaturze ({why}): plakietka z wiekiem."], []
    return "text", [], []


# --- Kolor przodu (etap 2) -------------------------------------------------------------------


def front_sketch(layers: CoverLayers, geometry: CoverGeometry) -> Image.Image:
    """Szkic przodu ze spadem dla modelu: kontury na białym tle, pusty pas na tytuł."""
    return layers.black.crop(geometry.px(geometry.front_panel)).convert("RGB")


def contour_match(line_art: np.ndarray, colored: Image.Image, radius: int) -> float:
    """Udział konturów szkicu, przy których obraz modelu ma ciemny piksel (w promieniu)."""
    if not line_art.any():
        return 1.0
    dark = (np.asarray(colored.convert("L")) < CONTOUR_DARK).astype(np.uint8)
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * radius + 1, 2 * radius + 1))
    near = cv2.dilate(dark, kernel) > 0
    return float(near[line_art].mean())


def _contour_mask(mask: np.ndarray) -> np.ndarray:
    return np.asarray(cv2.GaussianBlur(mask.astype(np.float32), (0, 0), CONTOUR_BLUR_PX))


def register_front(line_art: np.ndarray, colored: Image.Image) -> tuple[np.ndarray, float] | None:
    """Przekształcenie, które nakłada kontury obrazu modelu na kontury szkicu (macierz 2×3
    w pikselach `line_art`, zgodność ECC), albo None.

    Model przerysowuje cały szkic: na próbie z 17.11 przesunął go o ~4% wysokości
    i powiększył o 2%, więc ostre kontury 300 DPI nie trafiały w jego kolory.
    """
    dark = np.asarray(colored.convert("L")) < CONTOUR_DARK
    return ecc_affine(_contour_mask(line_art), _contour_mask(dark))


def apply_front_color(
    layers: CoverLayers,
    geometry: CoverGeometry,
    settings: CoverSettings,
    colored: Image.Image,
) -> tuple[float, bool, float | None]:
    """Kolor przodu z modelu: (zgodność konturów, czy nałożono kontury 300 DPI, zgodność
    dopasowania do szkicu albo None).

    Najpierw program cofa przesunięcie i skalowanie, które model wprowadził przy
    przerysowaniu szkicu (`register_front`), jeśli to poprawia zgodność konturów. Przy
    zgodności ≥ `contour_match_min` zostają ostre kontury K100 ze szkicu (mnożenie przez
    czerń). Przy przesunięciu program używa samego powiększonego obrazu modelu.
    """
    rect = geometry.px(geometry.front_panel)
    size = (rect[2] - rect[0], rect[3] - rect[1])
    colored = colored.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    # Porównanie w mniejszej skali: szybciej, a promień wyszukiwania i tak jest w calach.
    scale = min(1.0, CONTOUR_CHECK_PX / size[0])
    small = (max(1, round(size[0] * scale)), max(1, round(size[1] * scale)))
    sketch = layers.black.crop(rect).resize(small, Image.Resampling.BILINEAR)
    line_art = np.asarray(sketch) < 128
    radius = max(1, round(settings.contour_search_in * geometry.dpi * scale))
    colored_small = colored.resize(small, Image.Resampling.BILINEAR)
    match = contour_match(line_art, colored_small, radius)
    register_cc = None
    found = register_front(line_art, colored_small) if line_art.any() else None
    if found is not None:
        matrix, cc = found
        moved = Image.fromarray(warp_back(np.asarray(colored_small), matrix))
        moved_match = contour_match(line_art, moved, radius)
        if moved_match > match:
            full = matrix.copy()
            full[:, 2] /= scale  # przesunięcie liczone w mniejszej skali
            colored = Image.fromarray(warp_back(np.asarray(colored), full))
            match, register_cc = moved_match, cc
    overlay = match >= settings.contour_match_min
    if not overlay:
        layers.black.paste(Image.new("L", size, WHITE), rect[:2])
    layers.color.paste(colored, rect[:2])
    return round(match, 3), overlay, register_cc


def luminance(rgb: np.ndarray) -> np.ndarray:
    channels = rgb.astype(np.float64) / 255
    linear = np.where(channels <= 0.03928, channels / 12.92, ((channels + 0.055) / 1.055) ** 2.4)
    return np.asarray(linear @ np.array([0.2126, 0.7152, 0.0722]))


def contrast_ratio(first: np.ndarray, second: np.ndarray) -> float:
    """Kontrast WCAG między dwoma kolorami RGB (1–21)."""
    a, b = float(luminance(first)), float(luminance(second))
    return (max(a, b) + 0.05) / (min(a, b) + 0.05)


def title_contrast(layers: CoverLayers, rect: RectPx, *fills: tuple[int, int, int]) -> float:
    """Kontrast tytułu z tłem: lepszy z (wypełnienie, czarny obrys) wobec średniego tła;
    przy dwóch kolorach liter liczy się słabszy."""
    color = np.asarray(layers.color.crop(rect)).reshape(-1, 3)
    black = np.asarray(layers.black.crop(rect)).reshape(-1)
    keep = black == WHITE
    for fill in fills:
        keep &= np.any(color != fill, axis=1)
    if not keep.any():
        return 21.0
    background = color[keep].mean(axis=0)
    outline = contrast_ratio(np.zeros(3), background)
    return min(max(contrast_ratio(np.array(f), background), outline) for f in fills)


# --- Tył -----------------------------------------------------------------------------------


def thumbnail_grid(area: RectPx, count: int, aspect: float, gap: int) -> list[RectPx]:
    """Największe jednakowe miniatury (szerokość/wysokość = `aspect`) w siatce w `area`."""
    left, top, right, bottom = area
    width, height = right - left, bottom - top
    best: list[RectPx] = []
    best_w = 0.0
    for cols in range(1, count + 1):
        rows = -(-count // cols)
        cell_w = (width - gap * (cols - 1)) / cols
        cell_h = (height - gap * (rows - 1)) / rows
        if cell_w <= 0 or cell_h <= 0:
            continue
        thumb_w = min(cell_w, cell_h * aspect)
        if thumb_w <= best_w:
            continue
        best_w = thumb_w
        thumb_h = thumb_w / aspect
        grid_w = cols * thumb_w + gap * (cols - 1)
        grid_h = rows * thumb_h + gap * (rows - 1)
        x0 = left + (width - grid_w) / 2
        y0 = top + (height - grid_h) / 2
        best = []
        for index in range(count):
            row, col = divmod(index, cols)
            in_row = min(cols, count - row * cols)  # ostatni rząd wyśrodkowany
            row_x0 = x0 + (cols - in_row) * (thumb_w + gap) / 2
            x = row_x0 + col * (thumb_w + gap)
            y = y0 + row * (thumb_h + gap)
            best.append((round(x), round(y), round(x + thumb_w), round(y + thumb_h)))
    return best


def place_back(
    layers: CoverLayers,
    geometry: CoverGeometry,
    settings: CoverSettings,
    pages: list[Image.Image],
    reserved_top: int = 0,
) -> dict[str, RectPx]:
    """Miniatury stron w ramkach, w strefie tyłu nad polem kodu kreskowego.

    `reserved_top`: piksele u góry strefy zajęte przez opis (`back_text`)."""
    key = geometry.px(geometry.key_back)
    barcode = geometry.px(geometry.barcode)
    gap = round(GAP_IN * geometry.dpi)
    top = key[1] + (reserved_top + gap if reserved_top else 0)
    area = (key[0], top, key[2], min(key[3], barcode[1] - gap))
    first = pages[0]
    rects = thumbnail_grid(area, len(pages), first.width / first.height, gap)
    if len(rects) != len(pages):
        raise CoverError("miniatury nie mieszczą się na tylnej okładce")
    placements: dict[str, RectPx] = {}
    min_frame = settings.thumbnail_frame_min_pt / POINTS_PER_INCH * geometry.dpi
    for index, (page, rect) in enumerate(zip(pages, rects, strict=True), start=1):
        scale = (rect[2] - rect[0]) / page.width
        frame = max(
            round(min_frame), round(settings.thumbnail_frame_ratio * line_width_px(page) * scale)
        )
        paper = Image.new("L", (rect[2] - rect[0], rect[3] - rect[1]), BLACK)
        layers.paper.paste(paper, rect[:2])
        inner = (rect[0] + frame, rect[1] + frame, rect[2] - frame, rect[3] - frame)
        _paste_line_art(layers, page, inner)
        draw = ImageDraw.Draw(layers.black)
        draw.rectangle((rect[0], rect[1], rect[2] - 1, rect[3] - 1), outline=BLACK, width=frame)
        placements[f"thumbnail_{index}"] = rect
    return placements


@dataclass(frozen=True)
class BackText:
    lines: list[_Text]
    line_gap: int
    sentences: int  # ile zdań opisu się zmieściło
    size_pt: float

    @property
    def height(self) -> int:
        return int(
            sum(t.outline.shape[0] for t in self.lines) + self.line_gap * (len(self.lines) - 1)
        )


def wrap_words(words: list[str], font: ImageFont.FreeTypeFont, width: int) -> list[str] | None:
    """Słowa w liniach nie szerszych niż `width`; None, gdy jedno słowo się nie mieści."""
    lines: list[str] = []
    for word in words:
        candidate = f"{lines[-1]} {word}" if lines else word
        if lines and font.getlength(candidate) <= width:
            lines[-1] = candidate
        elif font.getlength(word) <= width:
            lines.append(word)
        else:
            return None
    return lines


def layout_back_text(
    geometry: CoverGeometry, settings: CoverSettings, text: str
) -> tuple[BackText | None, str | None]:
    """Opis na tyle: najwięcej zdań, które mieszczą się w `back_text_max_height` strefy,
    w największym rozmiarze od `back_text_pt` do `back_text_min_pt`."""
    left, top, right, bottom = geometry.px(geometry.key_back)
    max_height = (bottom - top) * settings.back_text_max_height
    sentences = [x for x in re.split(r"(?<=[.!?])\s+", " ".join(text.split())) if x]
    best: BackText | None = None
    size_pt = settings.back_text_pt
    while size_pt >= settings.back_text_min_pt and sentences:
        size = round(size_pt / POINTS_PER_INCH * geometry.dpi)
        radius = max(1, round(size * 0.06))
        font = load_font(settings.title_font_path, size, settings.title_font_variation)
        for count in range(len(sentences), 0, -1):
            if best is not None and count <= best.sentences:
                break
            lines = wrap_words(" ".join(sentences[:count]).split(), font, right - left - 2 * radius)
            if lines is None:
                continue
            block = BackText(
                [_outlined(line, font, radius) for line in lines],
                round(size * 0.2),
                count,
                size_pt,
            )
            if block.height <= max_height:
                best = block
                break
        if best is not None and best.sentences == len(sentences):
            break
        size_pt -= 1
    if best is None:
        return None, (
            f"opis nie mieści się na tyle w rozmiarze ≥ {settings.back_text_min_pt:g} pt; "
            "tył bez opisu"
        )
    return best, None


def paste_back_text(
    layers: CoverLayers, geometry: CoverGeometry, block: BackText, fill: tuple[int, int, int]
) -> RectPx:
    """Opis wyśrodkowany u góry strefy tyłu: wypełnienie w kolorze, obrys czarny K100."""
    left, top, right, _ = geometry.px(geometry.key_back)
    y = top
    rects = []
    for line in block.lines:
        w = line.outline.shape[1]
        rects.append(_paste_text(layers, line, (left + (right - left - w) // 2, y), fill))
        y += line.outline.shape[0] + block.line_gap
    return min(r[0] for r in rects), rects[0][1], max(r[2] for r in rects), rects[-1][3]


# --- Grzbiet -------------------------------------------------------------------------------


def place_spine(
    layers: CoverLayers, geometry: CoverGeometry, settings: CoverSettings, title: str
) -> tuple[RectPx | None, str | None]:
    """Tytuł na grzbiecie czytany z góry na dół; (prostokąt albo None, ostrzeżenie)."""
    minimum = max(settings.spine_text_min_pages, geometry.kdp.spine_text_kdp_min_pages)
    if geometry.pages_in_book < minimum:
        return None, None
    live = geometry.px(geometry.live_spine)
    width, height = live[2] - live[0], live[3] - live[1]
    size = round(settings.title_font_pt / POINTS_PER_INCH * geometry.dpi)
    font = load_font(settings.title_font_path, size, settings.title_font_variation)
    x0, y0, x1, y1 = font.getbbox(title)
    scale = min(1.0, width / (y1 - y0), height / (x1 - x0))
    size = int(size * scale)
    min_px = settings.spine_font_min_pt / POINTS_PER_INCH * geometry.dpi
    if size < min_px:
        return None, (
            f"tytuł nie mieści się na grzbiecie w rozmiarze ≥ {settings.spine_font_min_pt:g} pt; "
            "grzbiet bez tekstu"
        )
    while True:  # zaokrąglenia obrysu liter: zmniejszaj, aż napis zmieści się w strefie
        font = load_font(settings.title_font_path, size, settings.title_font_variation)
        mask = _text_mask(title, font).rotate(-90, expand=True, fillcolor=WHITE)
        if mask.width <= width and mask.height <= height:
            break
        size -= 1
        if size < min_px:
            return None, "tytuł nie mieści się na grzbiecie; grzbiet bez tekstu"
    x = live[0] + (width - mask.width) // 2
    y = live[1] + (height - mask.height) // 2
    return _paste_mask(layers, mask, (x, y)), None


# --- Całość --------------------------------------------------------------------------------


def place_spine_band(
    layers: CoverLayers, geometry: CoverGeometry, settings: CoverSettings, band: SpineBand
) -> RectPx:
    """Jednolity pas w warstwie koloru; tekst grzbietu (K100) zostaje nad nim."""
    rect = geometry.spine_band_px(settings.spine_band.overlap_in)
    layers.color.paste(band.rgb, rect)
    return rect


Colorize = Callable[[Image.Image], Image.Image]
PaintBack = Callable[[Image.Image], Image.Image]  # gotowy przód → tył z grzbietem (RGB)


def flatten(layers: CoverLayers, rect: RectPx) -> Image.Image:
    """Fragment okładki w RGB: kolor z nałożoną czernią K100 i papierem K0."""
    color = np.asarray(layers.color.crop(rect)).copy()
    color[np.asarray(layers.paper.crop(rect)) == BLACK] = (255, 255, 255)
    color[np.asarray(layers.black.crop(rect)) == BLACK] = (0, 0, 0)
    return Image.fromarray(color, mode="RGB")


def build_cover(
    geometry: CoverGeometry,
    settings: CoverSettings,
    front_page: Path,
    thumbnails: list[Path],
    title: str,
    subtitle: str,
    colorize: Colorize | None = None,
    paint_back: PaintBack | None = None,
    back_text: str | None = None,
    spine_band: Callable[[], SpineBand | None] | None = None,
    title_color: str = "config",
    print_delta: PrintDelta | None = None,
    subtitle_mode: SubtitleMode = "text",
    badge: BadgeRequest | None = None,
    title_halo: bool | None = None,
    title_style: TitleStyle = "none",
    phrases: tuple[str, ...] = (),
    tagline: str | None = None,
) -> CoverBuild:
    """Okładka w warstwach. `colorize(szkic przodu) -> obraz RGB` to kolor z modelu (etap 2);
    bez niego przód zostaje szkicem na białym tle. `paint_back(gotowy przód) -> tył z
    grzbietem` (etap 3) działa tylko po pokolorowaniu przodu. `back_text`: opis na tyle.
    `spine_band` (po `paint_back`): pas na grzbiecie albo None, gdy styk jest dobry lub
    wygładzony. `title_color`: kolor tytułu z palety pokolorowanego przodu (`palette`, ze
    zmianą w druku z `print_delta`) albo z ustawień. `subtitle_mode` i `badge` (FR-31):
    podtytuł, plakietka z wiekiem zamiast niego albo oba. `title_color` może też być kolorem
    `#RRGGBB` (wygrywa z paletą), a `title_halo` dodaje białą otoczkę liter (None: z ustawień).
    `title_style` i `phrases` (#159): fraza rodzaju z tytułu wyróżniona wstążką, paskiem albo
    kolorem. `tagline`: hasło po łuku u dołu przodu."""
    if title_halo is not None and title_halo != settings.title_halo:
        settings = settings.model_copy(update={"title_halo": title_halo})
    layers = CoverLayers.blank(geometry.size_px)
    with Image.open(front_page) as img:
        front = img.convert("L")
    pages = []
    for path in thumbnails:
        with Image.open(path) as img:
            pages.append(img.convert("L"))
    build = CoverBuild(layers=layers)
    build.placements["front_art"] = place_front_art(layers, geometry, settings, front)
    text_block = None
    if back_text:
        text_block, text_warning = layout_back_text(geometry, settings, back_text)
        if text_warning is not None:
            build.warnings.append(text_warning)
    reserved = text_block.height if text_block is not None else 0
    build.placements.update(place_back(layers, geometry, settings, pages, reserved))
    spine, warning = place_spine(layers, geometry, settings, title)
    if spine is not None:
        build.placements["spine_text"] = spine
        build.spine_text = True
    if warning is not None:
        build.warnings.append(warning)

    if colorize is not None:
        colored = colorize(front_sketch(layers, geometry))
        build.contour_match, build.contours_overlay, build.register_cc = apply_front_color(
            layers, geometry, settings, colored
        )
        build.colorized = True
        if not build.contours_overlay:
            build.warnings.append(
                f"kontury z modelu przesunięte (zgodność {build.contour_match:.0%}); "
                "przód bez nałożonych konturów 300 DPI"
            )
        if paint_back is not None:
            front_rect = geometry.px(geometry.front_panel)
            back = paint_back(flatten(layers, front_rect))
            size = (front_rect[0], geometry.size_px[1])
            if back.size != size:
                back = back.resize(size, Image.Resampling.LANCZOS)
            layers.color.paste(back.convert("RGB"), (0, 0))
            build.back_painted = True
            build.spine_band = spine_band() if spine_band is not None else None
            if build.spine_band is not None:
                build.placements["spine_band"] = place_spine_band(
                    layers, geometry, settings, build.spine_band
                )

    if text_block is not None:
        build.placements["back_text"] = paste_back_text(
            layers, geometry, text_block, settings.title_fill_rgb
        )
        build.back_text = True

    colors = _title_colors(build, geometry, settings, title_color, print_delta)
    build.title_colors = colors
    layout = None
    if title_style != "none" and phrases:
        layout = _title_layout(build, geometry, settings, title, title_style, phrases, print_delta)
    mode, notes, warnings = resolve_subtitle_mode(
        subtitle_mode, badge, geometry, settings, title, subtitle, layout
    )
    build.subtitle_mode = mode
    build.badge_possible = badge is not None
    build.notes += notes
    build.warnings += warnings
    band_subtitle = subtitle if mode == "text" else ""
    # Fraza kończąca tytuł idzie na dół przodu; z podtytułem w pasie zostaje przed nim, żeby
    # tytuł czytał się w całości.
    if (
        layout is not None
        and layout.style != "color"
        and not layout.parts.after
        and not band_subtitle
    ):
        layout = replace(layout, position="bottom")
    build.title_layout = layout
    titles = place_titles(
        layers,
        geometry,
        settings,
        title,
        band_subtitle,
        (colors.title, colors.subtitle),
        layout,
        alternate=layout is not None and colors.source == "palette",
        # Bez podtytułu i plakietki tytuł ma miejsce aż do góry grafiki (FR-31, `none`).
        lower=build.placements["front_art"][1] if mode == "none" else None,
    )
    build.placements.update(titles.placements)
    # Dół przodu od krawędzi w górę: hasło, mały podtytuł, wstążka, nad nimi plakietka.
    gap = round(GAP_IN * geometry.dpi)
    lower = geometry.px(geometry.key_front)[3]
    limit: int | None = None
    if tagline:
        rect = place_tagline(layers, geometry, settings, tagline, colors.subtitle)
        build.placements["tagline"] = rect
        build.tagline = tagline
        limit = rect[1]
        lower = limit - gap
        build.warnings.append(
            f"hasło „{tagline}” to tekst spoza tytułu: KDP wymaga, żeby okładka zgadzała się "
            "z metadanymi, więc może je zakwestionować"
        )
    small_height: int | None = None
    if mode == "badge_small_subtitle" and subtitle:
        rect, small_height = place_small_subtitle(
            layers, geometry, settings, subtitle, colors.subtitle, titles.title_size, lower
        )
        build.placements["subtitle"] = rect
        limit = rect[1]
        lower = limit - gap
    if layout is not None and layout.position == "bottom":
        rect = place_bottom_phrase(layers, geometry, settings, layout, titles.title_size, lower)
        build.placements["title_phrase"] = rect
        limit = rect[1]
    if mode in ("badge", "badge_small_subtitle") and badge is not None:
        area = _badge_area(geometry, settings, limit)
        build.age_badge = place_age_badge(build, geometry, settings, badge, area, print_delta)
        build.placements["age_badge"] = build.age_badge.rect
    sub_height = titles.subtitle_letter_height_px if mode == "text" else small_height
    if sub_height is not None:
        build.subtitle_thumb_px = round(sub_height * thumbnail_scale(geometry, settings), 1)
    check_readability(build, geometry, settings, titles)
    check_placements(build, geometry)
    return build


def _title_layout(
    build: CoverBuild,
    geometry: CoverGeometry,
    settings: CoverSettings,
    title: str,
    style: TitleStyle,
    phrases: tuple[str, ...],
    print_delta: PrintDelta | None,
) -> TitleLayout | None:
    """Odcinki tytułu i kolory wyróżnienia (#159); None, gdy tytuł nie ma frazy rodzaju."""
    parts = split_title(title, phrases)
    if parts is None:
        build.warnings.append(
            f"tytuł nie zawiera frazy „{phrases[0]}” razem z tematem: rysuję go bez wyróżnienia"
        )
        return None
    problems = parts_problems(title, parts)
    if problems:
        raise CoverError("; ".join(problems))
    rule = settings.title_layout
    colors = build.title_colors
    assert colors is not None
    # Kolor z palety inny niż litery tytułu: na wstążce pod białym napisem, a jako sama linia
    # inny też niż tło pasa tytułu. Bez kandydata `title_layout.fill_rgb`.
    band = geometry.px(geometry.key_front)
    bottom = band[1] + round((band[3] - band[1]) * settings.title_band)
    background = np.median(
        np.asarray(flatten(build.layers, (band[0], band[1], band[2], bottom))).reshape(-1, 3),
        axis=0,
    )
    text = np.array(rule.text_rgb)
    delta = settings.title_palette.min_delta_e
    candidates = [
        c.rgb
        for c in sorted(build.palette, key=lambda c: -_chroma(c.rgb))
        if _chroma(c.rgb) >= settings.title_palette.min_chroma
        and _delta_e(c.rgb, np.array(colors.title)) >= delta
        and (
            _delta_e(c.rgb, background) >= delta
            if style == "color"
            else contrast_ratio(np.array(c.rgb), text) >= settings.title_min_contrast
        )
    ]
    if print_delta is not None and candidates:
        changes = print_delta(candidates)
        candidates = [
            c
            for c, change in zip(candidates, changes, strict=True)
            if change <= settings.cmyk.gamut_warn_delta_e
        ]
    fill = candidates[0] if candidates else rule.fill_rgb
    return TitleLayout(style, parts, "band", fill, rule.text_rgb)


def _title_colors(
    build: CoverBuild,
    geometry: CoverGeometry,
    settings: CoverSettings,
    mode: str,
    print_delta: PrintDelta | None,
) -> TitleColors:
    """Paleta pokolorowanego przodu (przed tytułem) i kolory tytułu (#135).

    Bez koloru z modelu przód to szkic na białym tle: palety nie ma, kolory z ustawień.
    Kolor podany wprost (`#RRGGBB`) tytuł ma zawsze, także na szkicu bez koloru."""
    manual = None if mode in TITLE_COLOR_MODES else parse_color(mode)
    if not build.colorized:
        return (
            config_title_colors(settings)
            if manual is None
            else manual_title_colors(settings, manual)
        )
    front = np.asarray(flatten(build.layers, geometry.px(geometry.front_panel)))
    pixels = sample_pixels(front)
    build.palette = main_palette(pixels, settings.palette_min_share, settings.palette_merge_delta_e)
    if len(build.palette) > settings.palette_max_colors:
        build.warnings.append(
            f"przód ma {len(build.palette)} głównych kolorów (zalecane 3–"
            f"{settings.palette_max_colors}): w miniaturze może wyglądać na przeładowany"
        )
    if mode == "config":
        return config_title_colors(settings)
    if manual is not None:
        return manual_title_colors(settings, manual)
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    region = np.asarray(flatten(build.layers, (left, top, right, band)))
    background = band_colors(region, TITLE_BACKGROUND_BANDS)
    chosen = choose_title_colors(pixels, background, settings, print_delta)
    if chosen is None:
        build.warnings.append(
            "żaden kolor przodu nie nadaje się na tytuł (nasycony, inny niż tło pasa tytułu, "
            "stabilny w druku): tytuł w kolorach z ustawień (cover.title_fill_rgb)"
        )
        return config_title_colors(settings)
    return chosen


def check_readability(
    build: CoverBuild, geometry: CoverGeometry, settings: CoverSettings, titles: TitleInfo
) -> None:
    """Czytelność tytułu w miniaturze `thumbnail_check_px` (wyniki Amazon) i jego kontrast."""
    left, _, right, _ = geometry.px(geometry.front_panel)
    scale = settings.thumbnail_check_px / (right - left)
    build.title_thumb_px = round(titles.letter_height_px * scale, 1)
    assert titles.theme_rect is not None
    build.title_contrast = round(title_contrast(build.layers, titles.theme_rect, *titles.fills), 2)
    build.title_width = titles.width_share
    if build.title_width < settings.title_width_min:
        limit = (
            "miejsce nad grafiką (krótszy tytuł byłby większy)"
            if build.subtitle_mode == "none"
            else "wysokość pasa tytułu (cover.title_band)"
        )
        build.warnings.append(
            f"tytuł zajmuje {build.title_width:.0%} szerokości przodu (zalecane ≥ "
            f"{settings.title_width_min:.0%}): ogranicza go {limit}"
        )
    if build.title_thumb_px < settings.thumbnail_min_text_px:
        build.warnings.append(
            f"tytuł w miniaturze {settings.thumbnail_check_px} px ma litery wysokości "
            f"{build.title_thumb_px:g} px (zalecane ≥ {settings.thumbnail_min_text_px:g} px): "
            + (
                "skróć tytuł"
                if build.subtitle_mode == "none"
                else "skróć tytuł albo zwiększ cover.title_band"
            )
        )
    if build.title_contrast < settings.title_min_contrast:
        build.warnings.append(
            f"słaby kontrast tytułu z tłem ({build.title_contrast:g}:1, "
            f"zalecane ≥ {settings.title_min_contrast:g}:1)"
        )
    minimum = settings.thumbnail_min_text_px
    if build.subtitle_thumb_px is not None and build.subtitle_thumb_px < minimum:
        if build.subtitle_mode != "text":
            hint = "to mały podtytuł obok plakietki, w miniaturze liczy się plakietka"
        elif build.badge_possible:
            hint = "plakietka z wiekiem: --subtitle-mode badge"
        else:  # dorośli albo rynek bez tekstów plakietki (FR-31)
            hint = "skróć podtytuł; ta książka nie ma plakietki z wiekiem"
        build.warnings.append(
            f"podtytuł w miniaturze {settings.thumbnail_check_px} px ma litery wysokości "
            f"{build.subtitle_thumb_px:g} px (zalecane ≥ {minimum:g} px): {hint}"
        )
    badge = build.age_badge
    if badge is not None and badge.thumb_px < minimum:
        build.warnings.append(
            f"plakietka z wiekiem w miniaturze ma litery wysokości {badge.thumb_px:g} px "
            f"(zalecane ≥ {minimum:g} px): na przodzie zabrakło miejsca"
        )
    if build.spine_band is not None and build.spine_text:  # tekst grzbietu to czerń K100
        band = np.array(build.spine_band.rgb)
        build.spine_contrast = round(contrast_ratio(np.zeros(3), band), 2)
        if build.spine_contrast < settings.title_min_contrast:
            build.warnings.append(
                f"słaby kontrast tekstu grzbietu z pasem {hex_color(build.spine_band.rgb)} "
                f"({build.spine_contrast:g}:1, zalecane ≥ {settings.title_min_contrast:g}:1): "
                "wybierz jaśniejszy kolor (cover.spine_band.color_rgb)"
            )


def check_placements(build: CoverBuild, geometry: CoverGeometry) -> None:
    """Asercja rozmieszczenia (FR-15): elementy w swoich strefach, nic w polu kodu."""
    front = geometry.px(geometry.key_front)
    back = geometry.px(geometry.key_back)
    spine = geometry.px(geometry.live_spine)
    barcode = geometry.px(geometry.barcode)
    band = build.placements.get("spine_band")
    problems = []
    if band is not None and _overlaps(band, barcode):
        problems.append("pas na grzbiecie wchodzi w pole kodu kreskowego")
    badge = build.placements.get("age_badge")
    for name in ("title", "title_phrase", "subtitle", "tagline"):
        rect = build.placements.get(name)
        if badge is not None and rect is not None and _overlaps(badge, rect):
            problems.append(f"plakietka z wiekiem zasłania {name}")
    for name, rect in build.placements.items():
        if name == "spine_band":
            continue
        if band is not None and name != "spine_text" and _overlaps(rect, band):
            problems.append(f"pas na grzbiecie zasłania {name}")
        on_back = name.startswith("thumbnail") or name == "back_text"
        zone = spine if name == "spine_text" else back if on_back else front
        if not _inside(rect, zone):
            problems.append(f"{name} poza swoją strefą")
        if _overlaps(rect, barcode):
            problems.append(f"{name} wchodzi w pole kodu kreskowego")
    if problems:
        raise CoverError("; ".join(problems))


# --- Podgląd -------------------------------------------------------------------------------


def preview(
    cover: Image.Image, geometry: CoverGeometry, template: Path | None = None
) -> Image.Image:
    """`cover_preview.png`: linie cięcia i zgięcia, strefy, pole kodu, opcjonalnie szablon KDP."""
    img = cover.convert("RGB")
    if template is not None:
        with Image.open(template) as tpl:
            overlay = tpl.convert("RGB").resize(img.size, Image.Resampling.BILINEAR)
        img = Image.blend(img, overlay, 0.35)
    draw = ImageDraw.Draw(img, "RGBA")
    line = max(2, geometry.dpi // 100)
    barcode = geometry.px(geometry.barcode)
    draw.rectangle(barcode, fill=(255, 230, 0, 140), outline=(200, 160, 0, 255), width=line)
    for rect, color in (
        (geometry.px(geometry.trim_box), (0, 0, 0, 255)),
        (geometry.px(geometry.live_back), (0, 160, 0, 255)),
        (geometry.px(geometry.live_front), (0, 160, 0, 255)),
        (geometry.px(geometry.live_spine), (0, 160, 0, 255)),
        (geometry.px(geometry.key_back), (255, 120, 0, 255)),
        (geometry.px(geometry.key_front), (255, 120, 0, 255)),
    ):
        if rect[2] > rect[0] and rect[3] > rect[1]:
            draw.rectangle(rect, outline=color, width=line)
    height = img.height
    dash = geometry.dpi // 10
    for fold in geometry.folds_x:
        x = round(fold * geometry.dpi)
        for y in range(0, height, dash * 2):
            draw.line((x, y, x, min(height, y + dash)), fill=(18, 6, 220, 255), width=line)
    return img


def front_crop(cover: Image.Image, geometry: CoverGeometry) -> Image.Image:
    """Sam przód po przycięciu (`front.png`, np. do reklam)."""
    _, top, right, bottom = geometry.trim_box
    return cover.crop(geometry.px((geometry.folds_x[1], top, right, bottom)))


def thumbnail(front: Image.Image, width: int) -> Image.Image:
    """Przód po przycięciu zmniejszony do `width` px (`thumb.png`, jak w wynikach Amazona)."""
    height = max(1, round(front.height * width / front.width))
    return front.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
