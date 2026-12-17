"""FR-15: kolory z palety przodu: pas na grzbiecie, kolor tytułu i paleta okładki (#135).

Pas na grzbiecie (opcja) powstaje, gdy żadna próba tyłu nie przejdzie kontroli styku. Pas ma
szerokość grzbietu i równą zakładkę na tył i przód, więc rozrzut zgięcia w drukarni wypada na
pasie. Kolor wybiera program, bez modelu: musi już być na przodzie okładki (paleta grupowana
w Lab, udział co najmniej `min_share`), różnić się od barw przy obu krawędziach pasa
(`min_delta_e`) i nie zmieniać się mocno w druku (CMYK). Z takich kolorów wygrywa odcień
najbliższy `hue`, a bez niego najbardziej nasycony. `color_rgb` nadpisuje wybór.

Tytuł (`title_color: palette`) dostaje ten sam rodzaj koloru: z palety przodu, nasycony,
inny niż tło pasa tytułu i stabilny w druku; wygrywa najbardziej nasycony. `main_palette()`
łączy bliskie odcienie w główne kolory przodu (manifest `cover.palette`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np

from kdp_studio.config import CoverSettings, KdpCover, SpineBandHue
from kdp_studio.pipeline.cover_colors import band_colors, to_lab
from kdp_studio.pipeline.cover_geometry import RectPx

RGB = tuple[int, int, int]
PrintDelta = Callable[[Sequence[RGB]], list[float]]  # ΔE każdego koloru po przeliczeniu na CMYK
WHITE_RGB: RGB = (255, 255, 255)

SAMPLE_PX = 400  # tyle kolumn przodu (co n-ty piksel) wystarczy do palety
PALETTE_BIN = 5.0  # bok kostki w Lab, w której kolory liczą się jako ten sam
PALETTE_RADIUS = 12.0  # kostki w tej odległości (ΔE) od częstszej tworzą jeden kolor
OUTLINE_MAX_L = 20.0  # tak ciemne i bezbarwne piksele to kontury, nie kolor okładki
OUTLINE_MAX_CHROMA = 15.0

# Wzorcowe kolory odcieni `hue`; liczy się tylko ich kąt w Lab.
HUES: dict[SpineBandHue, RGB] = {
    "red": (205, 30, 45),
    "orange": (245, 130, 30),
    "yellow": (250, 205, 40),
    "green": (50, 150, 70),
    "turquoise": (40, 170, 175),
    "blue": (40, 95, 190),
    "purple": (125, 65, 165),
    "pink": (235, 95, 155),
}


@dataclass(frozen=True)
class SpineBand:
    """Wybrany kolor pasa i liczby, które go uzasadniają (trafiają do manifestu)."""

    rgb: RGB
    source: Literal["palette", "config"]
    share: float  # udział koloru na okładce poza pasem
    delta_e: float  # najmniejsza różnica od barw przy krawędziach pasa
    print_delta_e: float  # zmiana koloru w druku


def overlap_problem(kdp: KdpCover, settings: CoverSettings) -> str | None:
    """Zakładka, przy której pas sięgnąłby tekstu, miniatur albo pola kodu kreskowego.

    Sprawdzana przed wywołaniami modelu, żeby kontrola rozmieszczenia nie odrzuciła
    okładki po zapłaconych obrazach."""
    limit = min(kdp.safe_in, kdp.barcode.from_spine_in, settings.key_margin_in)
    overlap = settings.spine_band.overlap_in
    if overlap <= limit:
        return None
    return (
        f'cover.spine_band.overlap_in: {overlap:g}" to za dużo, najwyżej {limit:g}" '
        "(strefa bezpieczna, key_margin_in i odstęp pola kodu kreskowego od grzbietu)"
    )


def _chroma(lab: np.ndarray) -> np.ndarray:
    return np.asarray(np.hypot(lab[..., 1], lab[..., 2]))


def hue_distance(lab: np.ndarray, hue: SpineBandHue) -> np.ndarray:
    """Odległość kąta odcienia kolorów Lab (… × 3) od `hue` w stopniach (0–180)."""
    target = to_lab(np.array(HUES[hue]))
    angle = np.degrees(np.arctan2(lab[..., 2], lab[..., 1]) - np.arctan2(target[2], target[1]))
    return np.asarray(np.abs((angle + 180) % 360 - 180))


def _sampled(img: np.ndarray, step: int) -> np.ndarray:
    """Co `step`-ty piksel: średnia z sąsiadów dałaby na krawędziach kolory spoza okładki."""
    return img[::step, ::step].reshape(-1, 3)


def _bins(lab: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(środki kostek w Lab, liczby pikseli, numer kostki każdego piksela)."""
    cubes = np.floor(lab / PALETTE_BIN).astype(int)
    _, index, counts = np.unique(cubes, axis=0, return_inverse=True, return_counts=True)
    index = index.reshape(-1)
    sums = np.stack([np.bincount(index, weights=lab[:, c]) for c in range(3)], axis=1)
    return sums / counts[:, None], counts, index


def front_palette(front: np.ndarray) -> np.ndarray:
    """Kolory przodu (N × 3 piksele RGB) od najczęstszego → M × 3 RGB, bez konturów.

    Każdy kolor to średnia najczęstszej kostki w swojej grupie, więc naprawdę jest na
    okładce (średnia całej grupy mogłaby wypaść między odcieniami)."""
    lab = to_lab(front)
    color = ~((lab[:, 0] < OUTLINE_MAX_L) & (_chroma(lab) < OUTLINE_MAX_CHROMA))
    front, lab = front[color], lab[color]
    if not len(front):
        return np.empty((0, 3), int)
    centers, counts, index = _bins(lab)
    seeds: list[int] = []
    for cube in np.argsort(-counts, kind="stable"):
        if seeds:
            distance = np.linalg.norm(centers[seeds] - centers[cube], axis=1)
            if distance.min() <= PALETTE_RADIUS:
                continue
        seeds.append(int(cube))
    return np.array([front[index == seed].mean(axis=0).round() for seed in seeds]).astype(int)


def color_shares(colors: np.ndarray, pixels: np.ndarray) -> np.ndarray:
    """Udział pikseli, którym najbliżej do danego koloru (i nie dalej niż PALETTE_RADIUS)."""
    centers, counts, _ = _bins(to_lab(pixels))
    distance = np.linalg.norm(centers[:, None] - to_lab(colors)[None], axis=2)
    nearest = distance.argmin(axis=1)
    near = distance.min(axis=1) <= PALETTE_RADIUS
    totals = np.bincount(nearest[near], weights=counts[near], minlength=len(colors))
    return np.asarray(totals / len(pixels))


def choose_band(
    front: np.ndarray,
    back: np.ndarray,
    rect: RectPx,
    strip_px: int,
    settings: CoverSettings,
    print_delta: PrintDelta,
) -> SpineBand | None:
    """Kolor pasa `rect` (piksele okładki) albo None, gdy żaden kolor przodu się nie nadaje.

    `front`: przód ze spadem, `back`: tył z grzbietem ze spadem (H × W × 3, RGB)."""
    band = settings.spine_band
    # Udział i barwy krawędzi liczą się z tego, co pas zostawi widoczne.
    visible_back = back[:, : rect[0]]
    visible_front = front[:, rect[2] - back.shape[1] :]
    step = max(1, front.shape[1] // SAMPLE_PX)
    front_px = _sampled(visible_front, step)
    cover_px = np.concatenate([front_px, _sampled(visible_back, step)])
    edges = to_lab(
        np.concatenate(
            [
                band_colors(visible_back[:, -strip_px:], settings.seam_bands),
                band_colors(visible_front[:, :strip_px], settings.seam_bands),
            ]
        )
    )
    manual = band.color_rgb is not None
    colors = np.array([band.color_rgb]) if manual else front_palette(front_px)
    if not len(colors):
        return None
    lab = to_lab(colors)
    shares = color_shares(colors, cover_px)
    edge_delta = np.linalg.norm(lab[:, None] - edges[None], axis=2).min(axis=1)
    if not manual:
        keep = (shares >= band.min_share) & (edge_delta >= band.min_delta_e)
        colors, lab = colors[keep], lab[keep]
        shares, edge_delta = shares[keep], edge_delta[keep]
    candidates = [
        SpineBand(
            rgb=(int(rgb[0]), int(rgb[1]), int(rgb[2])),
            source="config" if manual else "palette",
            share=round(float(share), 4),
            delta_e=round(float(delta), 2),
            print_delta_e=0.0,
        )
        for rgb, share, delta in zip(colors, shares, edge_delta, strict=True)
    ]
    return _pick(candidates, lab, settings, print_delta)


def _pick(
    candidates: list[SpineBand],
    lab: np.ndarray,
    settings: CoverSettings,
    print_delta: PrintDelta,
) -> SpineBand | None:
    """Najlepszy kandydat, który zachowuje kolor w druku; kolor z konfiguracji bez warunków."""
    if not candidates:
        return None
    band = settings.spine_band
    chroma, distance = _chroma(lab), hue_distance(lab, band.hue)
    printed = print_delta([c.rgb for c in candidates])
    ranked: list[tuple[tuple[int, float], SpineBand]] = []
    for c, saturation, hue, change in zip(candidates, chroma, distance, printed, strict=True):
        if c.source == "palette" and change > settings.cmyk.gamut_warn_delta_e:
            continue
        wanted = saturation >= band.min_chroma and hue <= band.hue_tolerance
        key = (0, float(hue)) if wanted else (1, -float(saturation))
        found = SpineBand(c.rgb, c.source, c.share, c.delta_e, round(change, 2))
        ranked.append((key, found))
    return min(ranked, key=lambda item: item[0])[1] if ranked else None


# --- Paleta przodu i kolor tytułu (#135) ----------------------------------------------------


def _rgb(color: np.ndarray) -> RGB:
    return int(color[0]), int(color[1]), int(color[2])


def sample_pixels(img: np.ndarray) -> np.ndarray:
    """Piksele obrazu (H × W × 3) co n-ty, tyle, ile potrzeba do palety → N × 3."""
    return _sampled(img, max(1, img.shape[1] // SAMPLE_PX))


@dataclass(frozen=True)
class PaletteColor:
    rgb: RGB
    share: float  # udział na przodzie razem z bliskimi odcieniami


def main_palette(pixels: np.ndarray, min_share: float, merge_delta_e: float) -> list[PaletteColor]:
    """Główne kolory przodu (N × 3 piksele RGB) od najczęstszego.

    Paleta `front_palette()` rozbija gradient nieba na kilka odcieni, a kurs liczy go jako
    jeden kolor: odcienie w promieniu `merge_delta_e` od częstszego łączą się z nim (barwą
    zostaje częstszy), liczą się grupy z udziałem co najmniej `min_share`."""
    colors = front_palette(pixels)
    if not len(colors):
        return []
    shares = color_shares(colors, pixels)
    lab = to_lab(colors)
    groups: list[tuple[int, float]] = []
    for index in np.argsort(-shares, kind="stable"):
        for number, (seed, total) in enumerate(groups):
            if np.linalg.norm(lab[seed] - lab[index]) <= merge_delta_e:
                groups[number] = (seed, total + float(shares[index]))
                break
        else:
            groups.append((int(index), float(shares[index])))
    found = [PaletteColor(_rgb(colors[seed]), round(total, 4)) for seed, total in groups]
    return sorted((c for c in found if c.share >= min_share), key=lambda c: -c.share)


@dataclass(frozen=True)
class TitleColors:
    """Wypełnienie tytułu i podtytułu (obrys zawsze czarny K100) i skąd jest."""

    title: RGB
    subtitle: RGB
    source: Literal["palette", "config", "manual"]  # manual: --title-color z kolorem
    title_delta_e: float | None = None  # różnica od tła pasa tytułu
    title_share: float | None = None  # udział koloru tytułu na przodzie


def config_title_colors(settings: CoverSettings) -> TitleColors:
    return TitleColors(settings.title_fill_rgb, settings.subtitle_fill_rgb, "config")


def manual_title_colors(settings: CoverSettings, title: RGB) -> TitleColors:
    """Tytuł w kolorze podanym przez użytkownika (--title-color #RRGGBB); podtytuł biały,
    a przy białym tytule `subtitle_fill_rgb`."""
    subtitle = settings.subtitle_fill_rgb if title == WHITE_RGB else WHITE_RGB
    return TitleColors(title, subtitle, "manual")


def choose_title_colors(
    pixels: np.ndarray,
    background: np.ndarray,
    settings: CoverSettings,
    print_delta: PrintDelta | None,
) -> TitleColors | None:
    """Kolory tytułu z palety przodu albo None, gdy żaden kolor się nie nadaje.

    `pixels`: piksele przodu (N × 3 RGB), `background`: barwy tła pasa tytułu (k × 3 RGB,
    wiersze NaN pomija; liczy się najbliższa). Kolor tytułu: udział ≥ `min_share`, nasycenie
    ≥ `min_chroma`, ΔE od tła ≥ `min_delta_e`, zmiana w druku ≤ `gamut_warn_delta_e`;
    wygrywa najbardziej nasycony. Podtytuł: następny taki kolor o ΔE ≥ `min_delta_e` od
    koloru tytułu, a bez niego biel."""
    rule = settings.title_palette
    colors = front_palette(pixels)
    background = background[~np.isnan(background).any(axis=1)]
    if not len(colors) or not len(background):
        return None
    lab = to_lab(colors)
    shares = color_shares(colors, pixels)
    chroma = _chroma(lab)
    delta = np.linalg.norm(lab[:, None] - to_lab(background)[None], axis=2).min(axis=1)
    keep = (shares >= rule.min_share) & (chroma >= rule.min_chroma) & (delta >= rule.min_delta_e)
    order = [int(i) for i in np.argsort(-chroma, kind="stable") if keep[i]]
    if print_delta is not None and order:
        printed = print_delta([_rgb(colors[i]) for i in order])
        limit = settings.cmyk.gamut_warn_delta_e
        order = [i for i, change in zip(order, printed, strict=True) if change <= limit]
    if not order:
        return None
    title = order[0]
    second = next(
        (i for i in order[1:] if np.linalg.norm(lab[i] - lab[title]) >= rule.min_delta_e), None
    )
    return TitleColors(
        title=_rgb(colors[title]),
        subtitle=WHITE_RGB if second is None else _rgb(colors[second]),
        source="palette",
        title_delta_e=round(float(delta[title]), 2),
        title_share=round(float(shares[title]), 4),
    )
