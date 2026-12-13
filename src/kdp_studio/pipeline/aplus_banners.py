"""FR-24, układ `banners` (#131): trzy banery 970 × 600 z napisami na obrazie, bez modelu.

Tło jest jedno na książkę (z modelu obrazu albo jednolite) i każdy baner bierze z niego inny
wycinek. Napisy, zawijas, okładkę i karty ze stronami rysuje program. Każdy napis musi być
czytelny na telefonie, gdzie baner ma ok. 1/3 szerokości: tekst maleje i dzieli się na wiersze
tylko do wielkości `min_letter_px`, a napis, który się wtedy nie mieści, to `BannerError`.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from kdp_studio.config import AplusBanners, AplusFan
from kdp_studio.pipeline import aplus_images as images
from kdp_studio.pipeline.cover import luminance, wrap_words
from kdp_studio.pipeline.fonts import load_font, missing_chars

RGB = tuple[int, int, int]
Rect = tuple[int, int, int, int]  # lewo, góra, prawo, dół

# Kadr tła każdego banera: położenie wycinka w poziomie i w pionie (0–1).
CROPS: dict[str, tuple[float, float]] = {
    "banner_cover": (0.0, 0.5),
    "banner_colored": (0.5, 0.0),
    "banner_pages": (1.0, 0.0),
}
LIGHT_PATCH: RGB = (255, 252, 245)
DARK_PATCH: RGB = (35, 28, 32)
PATCH_ALPHAS = (0.45, 0.55, 0.65, 0.75, 0.85, 0.92)
LINE_PITCH = 1.1  # odstęp wierszy względem rozmiaru czcionki
MARGIN = 0.05  # od brzegu banera (ułamek szerokości)
BOOK_ANGLE = 5.0
CARD_ANGLES = {2: (2.0, -2.0), 3: (2.0, 0.0, -2.0)}


class BannerError(images.AplusImageError):
    """Napis nie mieści się na banerze w czytelnej wielkości albo nie da się go narysować."""


@dataclass(frozen=True)
class BannerStyle:
    """Czcionka napisów rynku (FR-19) i ustawienia `aplus.banners`."""

    font_path: Path
    variation: str | None
    settings: AplusBanners

    def font(self, size: int) -> ImageFont.FreeTypeFont:
        return load_font(self.font_path, size, self.variation)

    def smallest(self, banner_width: int) -> int:
        """Najmniejszy rozmiar czcionki, przy którym wielkie litery mają na telefonie
        `min_letter_px`."""
        wanted = self.settings.min_letter_px * banner_width / self.settings.phone_width
        size = max(1, math.floor(wanted))
        while cap_height(self.font(size)) < wanted:
            size += 1
        return size


@dataclass
class Banner:
    image: Image.Image
    boxes: dict[str, Rect] = field(default_factory=dict)  # napisy, okładka i karty
    letter_px: dict[str, float] = field(default_factory=dict)  # wielkie litery na telefonie
    contrast: float | None = None  # najgorszy kontrast napisów z tłem (WCAG)
    patch_alpha: float = 0.0  # plama pod tekstem; 0: niepotrzebna


@dataclass(frozen=True)
class _Text:
    """Napis podzielony na wiersze, z wymiarami liter bez odstępów nad nimi i pod nimi."""

    name: str
    lines: tuple[str, ...]
    font: ImageFont.FreeTypeFont
    top: int  # od linii bazowej pierwszego wiersza do góry liter
    width: int
    height: int


def cap_height(font: ImageFont.FreeTypeFont) -> float:
    box = font.getbbox("H", anchor="ls")
    return float(box[3] - box[1])


# --- Tło ---------------------------------------------------------------------------------------


def crop_backdrop(
    backdrop: Image.Image, size: tuple[int, int], zoom: float, at: tuple[float, float]
) -> Image.Image:
    """Wycinek tła w proporcji banera: `zoom` największego, który się mieści, w miejscu `at`."""
    aspect = size[0] / size[1]
    width = min(backdrop.width, backdrop.height * aspect) * zoom
    height = width / aspect
    left, top = (backdrop.width - width) * at[0], (backdrop.height - height) * at[1]
    return backdrop.convert("RGB").resize(
        size, Image.Resampling.LANCZOS, box=(left, top, left + width, top + height)
    )


# --- Napisy --------------------------------------------------------------------------------------


def _measure(name: str, lines: Sequence[str], font: ImageFont.FreeTypeFont) -> _Text:
    boxes = [font.getbbox(line, anchor="ls") for line in lines]
    top = math.ceil(-boxes[0][1])
    pitch = round(font.size * LINE_PITCH)
    return _Text(
        name=name,
        lines=tuple(lines),
        font=font,
        top=top,
        width=math.ceil(max(b[2] - min(0, b[0]) for b in boxes)),
        height=top + pitch * (len(lines) - 1) + math.ceil(max(0, boxes[-1][3])),
    )


def fit_text(
    name: str,
    text: str,
    style: BannerStyle,
    box: tuple[int, int],
    largest: int,
    max_lines: int,
    banner_width: int,
) -> _Text:
    """Napis w największej czcionce (najwyżej `largest`), w której mieści się w `box`
    w najwyżej `max_lines` wierszach; nie mniejszej niż czytelna na telefonie."""
    if missing := missing_chars(style.font_path, text):
        raise BannerError(
            f"napis „{text}”: czcionka {style.font_path.name} nie ma znaków „{missing}”"
        )
    words = text.split()
    smallest = style.smallest(banner_width)
    size = max(largest, smallest)
    while True:
        font = style.font(size)
        lines = wrap_words(words, font, box[0])
        if lines is not None and len(lines) <= max_lines:
            width = box[0]  # wiersze podobnej długości: najwęższy układ z tą samą ich liczbą
            while (tighter := wrap_words(words, font, width := int(width * 0.95))) is not None:
                if len(tighter) != len(lines):
                    break
                lines = tighter
            measured = _measure(name, lines, font)
            if measured.height <= box[1] and measured.width <= box[0]:
                return measured
        if size == smallest:
            raise BannerError(
                f"napis „{text}” nie mieści się na banerze w wielkości czytelnej na telefonie "
                f"(litery {style.settings.min_letter_px:g} px przy szerokości "
                f"{style.settings.phone_width} px): skróć go w aplus/texts.yaml"
            )
        size = max(smallest, int(size * 0.96))


def _fewest_lines(
    name: str,
    text: str,
    style: BannerStyle,
    box: tuple[int, int],
    largest: int,
    banner_width: int,
) -> _Text:
    """Jeden wiersz, a dopiero gdy się nie mieści, dwa: więcej miejsca na karty pod napisem."""
    try:
        return fit_text(name, text, style, box, largest, 1, banner_width)
    except BannerError:
        return fit_text(name, text, style, box, largest, 2, banner_width)


def _contrast(color: RGB, areas: Sequence[np.ndarray]) -> float:
    """Najgorszy kontrast WCAG koloru z tłem napisów: w każdym obszarze liczy się najciemniejsze
    i najjaśniejsze miejsce (5. i 95. percentyl jasności, bez pojedynczych pikseli)."""
    own = float(luminance(np.array(color)))
    levels = [v for area in areas for v in np.percentile(luminance(area), (5, 95))]
    return float(min((max(own, v) + 0.05) / (min(own, v) + 0.05) for v in levels))


def _text_color(
    areas: Sequence[np.ndarray], settings: AplusBanners
) -> tuple[RGB, RGB, float, float]:
    """(kolor napisów, kolor plamy, krycie plamy, kontrast). Wygrywa najsłabsza plama, która
    wystarcza (0: samo tło), a przy tej samej sile kolor o lepszym kontraście."""
    best: tuple[RGB, RGB, float, float] | None = None
    for alpha in (0.0, *PATCH_ALPHAS):
        options = []
        for color in settings.text_colors:
            patch = DARK_PATCH if float(luminance(np.array(color))) > 0.4 else LIGHT_PATCH
            blended = [area * (1 - alpha) + np.array(patch) * alpha for area in areas]
            options.append((color, patch, alpha, _contrast(color, blended)))
        best = max(options, key=lambda option: option[3])
        if best[3] >= settings.min_contrast:
            break
    assert best is not None
    return best


def _prepare_text_area(
    banner: Banner, rects: Sequence[Rect], around: Rect, settings: AplusBanners
) -> RGB:
    """Kolor napisów (`rects`) najczytelniejszy na tym tle. Na tle za jasnym, za ciemnym albo
    pstrokatym cały blok (`around`) dostaje pod spód półprzezroczystą plamę."""
    areas = [np.asarray(banner.image.crop(rect), np.float64).reshape(-1, 3) for rect in rects]
    color, patch, banner.patch_alpha, banner.contrast = _text_color(areas, settings)
    if not banner.patch_alpha:
        return color
    rect = around
    width, height = banner.image.size
    pad = round(height * 0.035)
    mask = Image.new("L", (width, height), 0)
    # Rozmyty brzeg plamy kończy się poza literami, więc pod nimi plama ma pełną siłę.
    ImageDraw.Draw(mask).rounded_rectangle(
        (rect[0] - pad, rect[1] - pad, rect[2] + pad, rect[3] + pad),
        radius=pad,
        fill=round(255 * banner.patch_alpha),
    )
    mask = mask.filter(ImageFilter.GaussianBlur(pad / 3))
    banner.image.paste(Image.new("RGB", (width, height), patch), (0, 0), mask)
    return color


def _swoosh(image: Image.Image, rect: Rect, rgb: RGB) -> None:
    """Zawijas pod hasłem: łuk grubszy w środku, zwężony na końcach."""
    width, height = rect[2] - rect[0], rect[3] - rect[1]
    smooth = 4
    mask = Image.new("L", (width * smooth, height * smooth), 0)
    t = np.linspace(0, 1, 80)
    middle = height * (0.72 - 0.45 * np.sin(np.pi * t * 0.9))
    half = height * 0.24 * np.sin(np.pi * t) ** 0.7
    upper = list(zip(t * width * smooth, (middle - half) * smooth, strict=True))
    lower = list(zip(t * width * smooth, (middle + half) * smooth, strict=True))
    ImageDraw.Draw(mask).polygon([(float(x), float(y)) for x, y in upper + lower[::-1]], fill=255)
    mask = mask.resize((width, height), Image.Resampling.LANCZOS)
    image.paste(Image.new("RGB", (width, height), rgb), rect[:2], mask)


def _draw_texts(
    banner: Banner, texts: Sequence[_Text], center_x: int, top: int, style: BannerStyle
) -> int:
    """Napisy jeden pod drugim, wyśrodkowane; pod hasłem zawijas. Zwraca dolny brzeg bloku."""
    if not texts:
        return top
    height = banner.image.height
    gap, swoosh_h = round(height * 0.025), round(height * 0.035)
    places: list[tuple[_Text, int]] = []
    swoosh: Rect | None = None
    y = top
    for text in texts:
        if places:
            y += gap
        places.append((text, y))
        y += text.height
        if text.name == "headline":
            half = round(text.width * 0.36)
            y += round(gap * 0.6)
            swoosh = (center_x - half, y, center_x + half, y + swoosh_h)
            y += swoosh_h
    widest = max(t.width for t in texts)
    left = center_x - widest // 2
    rects = [
        (center_x - t.width // 2, at, center_x - t.width // 2 + t.width, at + t.height)
        for t, at in places
    ]
    color = _prepare_text_area(banner, rects, (left, top, left + widest, y), style.settings)
    draw = ImageDraw.Draw(banner.image)
    for (text, text_top), rect in zip(places, rects, strict=True):
        baseline = text_top + text.top
        for line in text.lines:
            draw.text((center_x, baseline), line, font=text.font, fill=color, anchor="ms")
            baseline += round(text.font.size * LINE_PITCH)
        banner.boxes[text.name] = rect
        scale = style.settings.phone_width / banner.image.width
        banner.letter_px[text.name] = round(cap_height(text.font) * scale, 2)
    if swoosh is not None:
        _swoosh(banner.image, swoosh, style.settings.accent)
        banner.boxes["swoosh"] = swoosh
    return y


# --- Banery --------------------------------------------------------------------------------------


def _place(
    banner: Banner, name: str, item: Image.Image, center: tuple[int, int], fan: AplusFan
) -> None:
    """Książka albo karta (RGBA) z cieniem, środkiem w `center`."""
    x, y = center[0] - item.width // 2, center[1] - item.height // 2
    canvas = banner.image.convert("RGBA")
    images.place(canvas, item, (x, y), fan, item.height)
    banner.image = canvas.convert("RGB")
    banner.boxes[name] = (x, y, x + item.width, y + item.height)


def cover_banner(
    backdrop: Image.Image,
    front: Image.Image,
    headline: str,
    sentence: str,
    style: BannerStyle,
    fan: AplusFan,
) -> Banner:
    """Baner okładki: po lewej hasło i zdanie o książce, po prawej makieta okładki.
    `backdrop`: wycinek tła w rozmiarze banera."""
    banner = Banner(backdrop.convert("RGB"))
    width, height = banner.image.size
    settings = style.settings
    left, right = round(width * MARGIN), round(width * 0.5)
    texts = []
    if headline.strip():
        size = round(height * settings.headline_size)
        box = (right - left, round(height * 0.46))
        texts.append(fit_text("headline", headline, style, box, size, 3, width))
    if sentence.strip():
        size = round(height * settings.text_size)
        box = (right - left, round(height * 0.27))
        texts.append(fit_text("sentence", sentence, style, box, size, 3, width))
    if texts:
        gaps = round(height * 0.075)  # zawijas i odstępy
        block = sum(t.height for t in texts) + gaps
        _draw_texts(banner, texts, (left + right) // 2, (height - block) // 2, style)
    region = (round(width * 0.55), round(height * 0.06), round(width * 0.96), round(height * 0.94))
    room = (region[2] - region[0], region[3] - region[1])
    face = room[1]
    book = images.flat_book(front, face, BOOK_ANGLE, fan.page_edge)
    while book.width > room[0] or book.height > room[1]:
        factor = min(room[0] / book.width, room[1] / book.height)
        face = int(face * factor * 0.99)
        book = images.flat_book(front, face, BOOK_ANGLE, fan.page_edge)
    center = ((region[0] + region[2]) // 2, (region[1] + region[3]) // 2)
    _place(banner, "book", book, center, fan)
    return banner


def _card(page: Image.Image, box: Rect, size: tuple[int, int], angle: float) -> Image.Image:
    """Biała karta z rysunkiem strony (`box`: bez marginesu strony), lekko obrócona."""
    card = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(card)
    radius = round(min(size) * 0.035)
    draw.rounded_rectangle(
        (0, 0, size[0] - 1, size[1] - 1),
        radius=radius,
        fill=(255, 255, 255, 255),
        outline=(*images.PAGE_LINE_RGB, 255),
        width=2,
    )
    inner = round(min(size) * 0.06)
    art = page.convert("RGB").crop(box)
    art = images.fit(art, (size[0] - 2 * inner, size[1] - 2 * inner))
    card.paste(art, ((size[0] - art.width) // 2, (size[1] - art.height) // 2))
    return card.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True)


def cards_banner(
    backdrop: Image.Image,
    pages: Sequence[Image.Image],
    headline: str,
    subheadline: str,
    style: BannerStyle,
    fan: AplusFan,
) -> Banner:
    """Baner z napisami u góry i stronami na białych kartach: „przed i po” (dwie karty) albo
    strony książki (trzy). Proporcje kart są z pierwszej strony."""
    banner = Banner(backdrop.convert("RGB"))
    width, height = banner.image.size
    settings = style.settings
    top = round(height * 0.06)
    box = (round(width * (1 - 2 * MARGIN) - height * 0.07), round(height * 0.25))
    texts = []
    if headline.strip():
        size = round(height * settings.headline_size)
        texts.append(_fewest_lines("headline", headline, style, box, size, width))
    if subheadline.strip():
        size = round(height * settings.text_size)
        texts.append(_fewest_lines("subheadline", subheadline, style, box, size, width))
    text_bottom = _draw_texts(banner, texts, width // 2, top, style)
    region_top = text_bottom + round(height * (0.055 if texts else 0))
    room = (round(width * (1 - 2 * MARGIN)), round(height * 0.95) - region_top)
    angles = CARD_ANGLES[len(pages)]
    boxes = [images.ink_box(page) for page in pages]
    if len(pages) == 2:  # „przed i po”: ten sam kadr, żeby kolory trafiły na te same linie
        boxes = [boxes[0]] * 2
    aspect = pages[0].width / pages[0].height
    gap = round(width * 0.025)
    card_h = room[1]
    while True:
        cards = [
            _card(page, box, (round(card_h * aspect), card_h), angle)
            for page, box, angle in zip(pages, boxes, angles, strict=True)
        ]
        span = sum(c.width for c in cards) + gap * (len(cards) - 1)
        tallest = max(c.height for c in cards)
        if span <= room[0] and tallest <= room[1]:
            break
        card_h = int(card_h * min(room[0] / span, room[1] / tallest) * 0.99)
    x = (width - span) // 2
    for k, card in enumerate(cards, start=1):
        center = (x + card.width // 2, region_top + room[1] // 2)
        _place(banner, f"card_{k}", card, center, fan)
        x += card.width + gap
    return banner
