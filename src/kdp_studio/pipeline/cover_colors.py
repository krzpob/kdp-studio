"""FR-15: próbki kolorów okładki, wspólne dla kontroli styku i pasa na grzbiecie."""

from __future__ import annotations

from itertools import pairwise

import cv2
import numpy as np


def to_lab(rgb: np.ndarray) -> np.ndarray:
    """sRGB (0–255) → Lab (L 0–100)."""
    data = np.asarray(rgb, dtype=np.float32).reshape(-1, 1, 3) / 255
    return np.asarray(cv2.cvtColor(data, cv2.COLOR_RGB2Lab)).reshape(np.shape(rgb))


def band_colors(strip: np.ndarray, bands: int, rows: np.ndarray | None = None) -> np.ndarray:
    """Mediana koloru w `bands` pasach poziomych pasa pikseli (H × W × 3) → bands × 3.

    `rows` (maska H): tylko te wiersze; pas bez żadnego wiersza dostaje NaN."""
    keep = np.ones(strip.shape[0], bool) if rows is None else rows
    edges = np.linspace(0, strip.shape[0], bands + 1).round().astype(int)
    out = np.full((bands, 3), np.nan)
    for index, (a, b) in enumerate(pairwise(edges)):
        band = strip[a:b][keep[a:b]]
        if band.size:
            out[index] = np.median(band.reshape(-1, 3), axis=0)
    return out


def hex_color(rgb: np.ndarray | tuple[int, int, int]) -> str:
    r, g, b = (round(float(v)) for v in rgb)
    return f"#{r:02X}{g:02X}{b:02X}"
