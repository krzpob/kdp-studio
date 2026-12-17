"""FR-31: plakietka z wiekiem na przodzie okładki. Kształty i tekst bez modelu obrazu.

Tu są tylko rzeczy bez warstw okładki: wybór kształtu i tekstu, maska kształtu (rysowana
wektorowo przez Pillow) i miejsce na tekst w środku kształtu. Rysowanie na okładce,
wybór rogu i kolory są w `pipeline/cover.py`, razem z tytułami.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

from kdp_studio.config import (
    AgeBadgeSettings,
    AgeBadgeTerms,
    BadgeLabel,
    BadgeShape,
    BadgeShapeChoice,
)


@dataclass(frozen=True)
class ShapeBox:
    """Proporcje kształtu i elipsa, w której mieści się tekst (ułamki ramki kształtu)."""

    aspect: float  # szerokość / wysokość ramki
    cx: float  # środek elipsy tekstu
    cy: float
    rx: float  # półosie elipsy tekstu
    ry: float


# Elipsa tekstu każdego kształtu, dobrana tak, żeby litery nie wchodziły na obrys.
BOXES: dict[BadgeShape, ShapeBox] = {
    "circle": ShapeBox(1.0, 0.5, 0.5, 0.5, 0.5),
    "starburst": ShapeBox(1.0, 0.5, 0.5, 0.4, 0.4),
    "cloud": ShapeBox(1.4, 0.5, 0.56, 0.36, 0.32),
    "snowflake": ShapeBox(1.0, 0.5, 0.5, 0.33, 0.33),
    "heart": ShapeBox(1.1, 0.5, 0.42, 0.33, 0.26),
    "egg": ShapeBox(0.8, 0.5, 0.56, 0.42, 0.36),
    "splat": ShapeBox(1.0, 0.5, 0.5, 0.33, 0.33),
}


def badge_lines(
    terms: AgeBadgeTerms | None, label: BadgeLabel, age_range: tuple[int, int] | None
) -> tuple[str, str] | None:
    """Linie plakietki; None dla dorosłych (bez `age_range`) i rynku bez `terms.age_badge`."""
    if terms is None or age_range is None:
        return None
    return terms.lines(label, age_range)


def _has_phrase(text: str, phrase: str) -> bool:
    pattern = r"(?<![a-z0-9])" + re.escape(phrase.lower()) + r"(?![a-z0-9])"
    return re.search(pattern, text) is not None


def choose_shape(
    settings: AgeBadgeSettings, choice: BadgeShapeChoice, words: Iterable[str]
) -> BadgeShape:
    """Kształt plakietki: wybrany albo przy `auto` pierwszy z `theme_shapes`, którego słowo
    jest w motywie książki (`theme_anchors`, tytuł), a bez dopasowania `default_shape`."""
    if choice != "auto":
        return choice
    text = " ".join(words).lower()
    for rule in settings.theme_shapes:
        if any(_has_phrase(text, word) for word in rule.words):
            return rule.shape
    return settings.default_shape


def shape_seed(*parts: str) -> int:
    """Ziarno plamy z tekstu (tytuł): ta sama okładka wychodzi zawsze tak samo."""
    digest = hashlib.sha256("\n".join(parts).encode()).hexdigest()
    return int(digest[:8], 16)


def box_size(shape: BadgeShape, text_w: float, text_h: float) -> tuple[int, int]:
    """Najmniejsza ramka kształtu, w której elipsa tekstu mieści prostokąt `text_w` × `text_h`.

    Prostokąt mieści się w elipsie o półosiach a, b, gdy (w/2a)² + (h/2b)² ≤ 1."""
    box = BOXES[shape]
    # a = rx · W, b = ry · W / aspect
    width = math.sqrt((text_w / (2 * box.rx)) ** 2 + (text_h * box.aspect / (2 * box.ry)) ** 2)
    return max(1, math.ceil(width)), max(1, math.ceil(width / box.aspect))


def text_center(shape: BadgeShape, size: tuple[int, int]) -> tuple[float, float]:
    box = BOXES[shape]
    return box.cx * size[0], box.cy * size[1]


def shape_mask(
    shape: BadgeShape, size: tuple[int, int], *, points: int = 16, seed: int = 0
) -> np.ndarray:
    """Kształt w ramce `size` jako maska (True = wnętrze plakietki)."""
    w, h = size
    img = Image.new("L", size, 0)
    draw = ImageDraw.Draw(img)
    if shape == "circle":
        draw.ellipse((0, 0, w - 1, h - 1), fill=255)
    elif shape == "starburst":
        draw.polygon(_star(w, h, points), fill=255)
    elif shape == "cloud":
        _cloud(draw, w, h)
    elif shape == "snowflake":
        _snowflake(draw, w, h)
    elif shape == "heart":
        _heart(draw, w, h)
    elif shape == "egg":
        draw.polygon(_egg(w, h), fill=255)
    else:
        _splat(draw, w, h, seed)
    return np.asarray(img) > 127


def _star(w: int, h: int, points: int) -> list[tuple[float, float]]:
    cx, cy = (w - 1) / 2, (h - 1) / 2
    outer = (w - 1) / 2, (h - 1) / 2
    inner = 0.82
    out = []
    for i in range(2 * points):
        angle = math.pi * i / points - math.pi / 2
        scale = 1.0 if i % 2 == 0 else inner
        out.append(
            (cx + outer[0] * scale * math.cos(angle), cy + outer[1] * scale * math.sin(angle))
        )
    return out


def _circle(draw: ImageDraw.ImageDraw, cx: float, cy: float, r: float) -> None:
    draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=255)


def _cloud(draw: ImageDraw.ImageDraw, w: int, h: int) -> None:
    """Chmurka: elipsa w środku i łuki wokół niej (koła na obwodzie)."""
    draw.ellipse((0.08 * w, 0.2 * h, 0.92 * w, 0.94 * h), fill=255)
    for fx, fy, fr in (
        (0.2, 0.62, 0.2),
        (0.34, 0.36, 0.22),
        (0.56, 0.27, 0.26),
        (0.78, 0.44, 0.21),
        (0.8, 0.7, 0.19),
        (0.5, 0.76, 0.22),
        (0.24, 0.8, 0.17),
    ):
        _circle(draw, fx * w, fy * h, fr * h)


def _snowflake(draw: ImageDraw.ImageDraw, w: int, h: int) -> None:
    """Płatek śniegu: duży sześciokąt w środku (na tekst) i 6 ramion z odgałęzieniami."""
    cx, cy = (w - 1) / 2, (h - 1) / 2
    radius = min(w, h) / 2 - 1
    hexagon = [
        (
            cx + 0.8 * radius * math.cos(math.pi / 3 * i),
            cy + 0.8 * radius * math.sin(math.pi / 3 * i),
        )
        for i in range(6)
    ]
    draw.polygon(hexagon, fill=255)
    stroke = max(1, round(0.1 * radius))
    for i in range(6):
        angle = math.pi / 3 * i + math.pi / 6
        dx, dy = math.cos(angle), math.sin(angle)
        tip = (cx + 0.97 * radius * dx, cy + 0.97 * radius * dy)
        draw.line((cx, cy, *tip), fill=255, width=stroke)
        _circle(draw, tip[0], tip[1], stroke * 0.6)
        for along, length in ((0.86, 0.2), (0.96, 0.1)):
            base = (cx + along * radius * dx, cy + along * radius * dy)
            for side in (-1, 1):
                branch = angle + side * math.pi / 3
                end = (
                    base[0] + length * radius * math.cos(branch),
                    base[1] + length * radius * math.sin(branch),
                )
                draw.line((*base, *end), fill=255, width=max(1, round(stroke * 0.8)))


def _heart(draw: ImageDraw.ImageDraw, w: int, h: int) -> None:
    """Serce: dwa koła u góry i trójkąt w dół."""
    r = 0.25 * w
    _circle(draw, 0.27 * w, 0.3 * h, r)
    _circle(draw, 0.73 * w, 0.3 * h, r)
    draw.polygon(
        [(0.02 * w, 0.4 * h), (0.98 * w, 0.4 * h), (0.5 * w, 0.99 * h)],
        fill=255,
    )
    draw.rectangle((0.27 * w, 0.3 * h, 0.73 * w, 0.45 * h), fill=255)


def _egg(w: int, h: int) -> list[tuple[float, float]]:
    """Jajko: elipsa węższa u góry (szerokość zależy od wysokości)."""
    out = []
    for i in range(120):
        t = 2 * math.pi * i / 120
        y = math.cos(t)  # 1 u dołu, -1 u góry
        x = math.sin(t) * (0.86 + 0.14 * y)
        out.append(((0.5 + 0.5 * x) * (w - 1), (0.5 + 0.5 * y) * (h - 1)))
    return out


def _splat(draw: ImageDraw.ImageDraw, w: int, h: int, seed: int) -> None:
    """Plama błota: nieregularny kleks z kilkoma kroplami wokół (kształt z ziarna)."""
    rng = np.random.default_rng(seed)
    cx, cy = (w - 1) / 2, (h - 1) / 2
    radius = min(w, h) / 2
    phases = rng.uniform(0, 2 * math.pi, 4)
    amps = rng.uniform(0.02, 0.04, 4)
    spikes = rng.choice(64, size=7, replace=False)
    outline = []
    for i in range(64):
        angle = 2 * math.pi * i / 64
        r = 0.8 + sum(
            a * math.sin((k + 2) * angle + p)
            for k, (a, p) in enumerate(zip(amps, phases, strict=True))
        )
        if i in spikes:
            r += 0.12
        outline.append((cx + radius * r * math.cos(angle), cy + radius * r * math.sin(angle)))
    draw.polygon(outline, fill=255)
    for angle in rng.uniform(0, 2 * math.pi, 5):
        distance = rng.uniform(0.84, 0.92)
        size = rng.uniform(0.04, 0.07)
        _circle(
            draw,
            cx + radius * distance * math.cos(angle),
            cy + radius * distance * math.sin(angle),
            radius * size,
        )
