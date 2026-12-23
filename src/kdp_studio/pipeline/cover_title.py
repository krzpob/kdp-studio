"""FR-15 (#159): tytuł na przodzie okładki z wyróżnioną frazą rodzaju książki.

Tytuł z metadanych dzieli się według frazy rynku (`terms.coloring_book`) na tytuł tematyczny,
frazę i resztę. KDP wymaga, żeby tytuł na okładce zgadzał się z metadanymi, więc odcinki
czytane od góry i od lewej dają dokładnie ten tytuł (`parts_problems()`); znikają najwyżej
łączniki i dwukropki między odcinkami. Tu są też kształty wstążki i łuk hasła.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw

# łączniki i dwukropki, które mogą zniknąć między odcinkami
SEPARATORS = " \t-\u2010\u2011\u2012\u2013\u2014:"
NOTCH = 0.35  # głębokość wcięcia końca wstążki względem jej wysokości


@dataclass(frozen=True)
class TitleParts:
    before: str  # tytuł tematyczny przed frazą
    phrase: str  # fraza rodzaju w pisowni z tytułu
    after: str  # reszta po frazie, np. „for Toddlers”


def split_title(title: str, phrases: Sequence[str]) -> TitleParts | None:
    """Ostatnie wystąpienie frazy rodzaju w tytule (całe słowa, bez wielkości liter);
    None, gdy tytuł jej nie ma albo składa się tylko z niej."""
    found: re.Match[str] | None = None
    for phrase in phrases:
        words = r"\s+".join(map(re.escape, phrase.split()))
        for match in re.finditer(rf"(?<!\w){words}(?!\w)", title, re.IGNORECASE):
            if found is None or match.start() > found.start():
                found = match
    if found is None:
        return None
    parts = TitleParts(
        title[: found.start()].strip(SEPARATORS),
        found.group(),
        title[found.end() :].strip(SEPARATORS),
    )
    return parts if parts.before or parts.after else None


def _letters(text: str) -> str:
    return "".join(c for c in text.casefold() if c not in SEPARATORS and not c.isspace())


def parts_problems(title: str, parts: TitleParts) -> list[str]:
    """Odcinki w kolejności czytania muszą dawać tytuł z metadanych (warunek KDP)."""
    joined = f"{parts.before} {parts.phrase} {parts.after}"
    if _letters(joined) == _letters(title):
        return []
    return [f"tytuł na okładce „{joined.strip()}” nie zgadza się z tytułem z metadanych „{title}”"]


def ribbon_mask(size: tuple[int, int], notched: bool) -> np.ndarray:
    """Maska wstążki (końce wcięte w „V”) albo prostego paska."""
    width, height = size
    if not notched:
        return np.ones((height, width), dtype=bool)
    notch = round(NOTCH * height)
    image = Image.new("1", size, 0)
    ImageDraw.Draw(image).polygon(
        [
            (0, 0),
            (width - 1, 0),
            (width - 1 - notch, (height - 1) / 2),
            (width - 1, height - 1),
            (0, height - 1),
            (notch, (height - 1) / 2),
        ],
        fill=1,
    )
    return np.asarray(image, dtype=bool)


def arch(mask: np.ndarray, rise: int) -> np.ndarray:
    """Maska wygięta w łuk: środek `rise` px wyżej niż końce (kolumny przesunięte w pionie)."""
    height, width = mask.shape
    bent = np.zeros((height + rise, width), dtype=mask.dtype)
    offsets = np.rint(rise * np.linspace(-1.0, 1.0, width) ** 2).astype(int)
    for column, offset in enumerate(offsets):
        bent[offset : offset + height, column] = mask[:, column]
    return bent
