"""FR-15, okładka pod miniaturkę (#135): tytuł na 80% szerokości, paleta przodu, kolor
tytułu z grafiki, miniaturka `cover/thumb.png` i kryterium QA `thumbnail`."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, ConfigError, CoverSettings, KdpCover, load_config
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.cover import CoverLayers, build_cover, place_titles, thumbnail
from kdp_studio.pipeline.cover_band import RGB, choose_title_colors, main_palette
from kdp_studio.pipeline.cover_geometry import CoverGeometry
from kdp_studio.pipeline.cover_vision import THUMBNAIL_GAP_PX, check_cover, qa_instructions
from kdp_studio.providers.base import ImageRequest, ImageResult, Usage
from kdp_studio.providers.fake import FakeVisionProvider
from tests.conftest import ConfigDirFactory, CoverVision, fake_settings
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_cover_front import ColoringProvider, _page, _png

GENERATE = ["generate", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
BOOK = Path("output/dinozaury_przedszkole_kawaii_letter")
ARG = str(BOOK)
SKY = (120, 180, 240)
LIGHT_SKY = (175, 220, 250)
RED = (210, 35, 40)
GREEN = (40, 160, 60)
GRAY = (128, 128, 128)


def _geometry(trim: tuple[float, float] = (8.5, 8.5), dpi: int = 100) -> CoverGeometry:
    return CoverGeometry(
        trim_in=trim, pages_in_book=62, kdp=KdpCover(), key_margin_in=0.375, dpi=dpi
    )


def _pixels(colors: dict[RGB, int]) -> np.ndarray:
    return np.array([rgb for rgb, count in colors.items() for _ in range(count)], np.uint8)


def _no_change(colors: Sequence[RGB]) -> list[float]:
    return [0.0] * len(colors)


# --- Paleta i kolor tytułu --------------------------------------------------------------------


def test_main_palette_merges_shades_and_drops_rare_colors() -> None:
    pixels = _pixels({SKY: 50, LIGHT_SKY: 30, RED: 15, GREEN: 2, (5, 5, 5): 40})
    palette = main_palette(pixels, min_share=0.05, merge_delta_e=30)
    # Dwa odcienie nieba to jeden kolor, kontury pominięte, rzadka zieleń poniżej progu.
    assert [c.rgb for c in palette] == [SKY, RED]
    assert palette[0].share == pytest.approx(80 / 137, abs=0.01)  # udział w całym przodzie
    assert main_palette(pixels, min_share=0.01, merge_delta_e=5)[1].rgb == LIGHT_SKY
    assert main_palette(np.zeros((10, 3), np.uint8), 0.01, 30) == []


def test_title_color_is_the_most_saturated_color_unlike_the_background(
    repo_config: AppConfig,
) -> None:
    settings = repo_config.settings.cover
    pixels = _pixels({SKY: 70, RED: 10, GREEN: 10, GRAY: 10})
    colors = choose_title_colors(pixels, np.array([SKY]), settings, _no_change)
    assert colors is not None
    assert (colors.title, colors.subtitle, colors.source) == (RED, GREEN, "palette")
    assert colors.title_delta_e is not None and colors.title_delta_e > 25
    assert colors.title_share == pytest.approx(0.1, abs=0.01)


def test_subtitle_is_white_without_a_second_color(repo_config: AppConfig) -> None:
    settings = repo_config.settings.cover
    colors = choose_title_colors(_pixels({SKY: 90, RED: 10}), np.array([SKY]), settings, None)
    assert colors is not None and (colors.title, colors.subtitle) == (RED, (255, 255, 255))


def test_title_color_conditions(repo_config: AppConfig) -> None:
    settings = repo_config.settings.cover
    background = np.array([SKY, [np.nan] * 3])  # pas bez wierszy nie liczy się
    # Kolor tła, szarość i rzadka czerwień się nie nadają.
    assert choose_title_colors(_pixels({SKY: 199, RED: 1}), background, settings, None) is None
    assert choose_title_colors(_pixels({SKY: 80, GRAY: 20}), background, settings, None) is None
    # Czerwone tło pasa tytułu: tytuł dostaje zieleń.
    colors = choose_title_colors(
        _pixels({RED: 60, GREEN: 20, SKY: 20}), np.array([RED]), settings, None
    )
    assert colors is not None and colors.title == GREEN

    def red_changes(rgbs: Sequence[RGB]) -> list[float]:
        return [99.0 if rgb == RED else 0.0 for rgb in rgbs]

    colors = choose_title_colors(
        _pixels({SKY: 60, RED: 20, GREEN: 20}), np.array([SKY]), settings, red_changes
    )
    assert colors is not None and colors.title == GREEN  # czerwień zmieni się w druku


def test_title_settings_are_validated(config_dir: ConfigDirFactory) -> None:
    settings = fake_settings()
    settings["cover"].update(title_width=0.6, title_width_min=0.7)
    config_dir(settings=settings)
    with pytest.raises(ConfigError, match="title_width_min"):
        load_config()
    assert CoverSettings().title_color == "palette"


# --- Tytuł na 80% szerokości ----------------------------------------------------------------


@pytest.mark.parametrize("title", ["Dinosaur Friends", "Christmas Trucks Coloring Book"])
def test_title_takes_title_width_of_the_front(repo_config: AppConfig, title: str) -> None:
    geometry = _geometry()
    settings = repo_config.settings.cover
    info = place_titles(
        CoverLayers.blank(geometry.size_px), geometry, settings, title, "for Kids Ages 6–8"
    )
    assert info.width_share == pytest.approx(0.8, abs=0.04)  # małe DPI: hinting zależy od systemu
    left, top, right, bottom = geometry.px(geometry.key_front)
    band = top + round((bottom - top) * settings.title_band)
    for x0, y0, x1, y1 in info.placements.values():
        assert left <= x0 and top <= y0 and x1 <= right and y1 <= band


def test_short_title_grows_past_title_font_pt(repo_config: AppConfig) -> None:
    geometry = _geometry()
    settings = repo_config.settings.cover
    info = place_titles(CoverLayers.blank(geometry.size_px), geometry, settings, "Cats", "")
    reference = settings.title_font_pt / 72 * geometry.dpi
    assert info.letter_height_px > reference


def test_title_band_limits_short_title_and_warns(repo_config: AppConfig, tmp_path: Path) -> None:
    settings = repo_config.settings.cover
    page = _page(tmp_path / "p.png")
    build = build_cover(_geometry(), settings, page, [page] * 3, "Cats", "for Kids")
    assert build.title_width < settings.title_width_min  # na 80% szerokości byłby za wysoki
    assert any(
        "szerokości przodu (zalecane ≥ 70%): ogranicza go wysokość pasa tytułu" in w
        for w in build.warnings
    )


# --- Kolor tytułu na okładce -----------------------------------------------------------------


def _sky_and_red(sketch: Image.Image) -> Image.Image:
    """„Model”: niebo w kolorze SKY, a dolna połowa szkicu (rysunek) czerwona."""
    gray = np.asarray(sketch.convert("L"), dtype=np.float64)[..., None] / 255
    colored = np.empty((*gray.shape[:2], 3))
    half = gray.shape[0] // 2
    colored[:half] = SKY
    colored[half:] = RED
    return Image.fromarray((gray * colored).astype(np.uint8), mode="RGB")


@pytest.mark.parametrize(("mode", "fill"), [("palette", RED), ("config", (255, 255, 255))])
def test_build_cover_fills_title_with_palette_color(
    repo_config: AppConfig, tmp_path: Path, mode: Any, fill: RGB
) -> None:
    page = _page(tmp_path / "p.png")
    settings = repo_config.settings.cover
    build = build_cover(
        _geometry(), settings, page, [page] * 3, "Dino Fun", "Kids",
        colorize=_sky_and_red, title_color=mode, print_delta=_no_change,
    )  # fmt: skip
    assert {c.rgb for c in build.palette} == {SKY, RED}
    assert build.title_colors is not None and build.title_colors.title == fill
    left, top, right, bottom = build.placements["title"]
    color = np.asarray(build.layers.color)[top:bottom, left:right]
    black = np.asarray(build.layers.black)[top:bottom, left:right]
    assert (np.all(color == fill, axis=2) & (black == 255)).any()


def test_too_many_colors_warn(repo_config: AppConfig, tmp_path: Path) -> None:
    settings = repo_config.settings.cover.model_copy(update={"palette_max_colors": 1})
    page = _page(tmp_path / "p.png")
    build = build_cover(_geometry(), settings, page, [page] * 3, "Dino", "", colorize=_sky_and_red)
    assert any("2 głównych kolorów (zalecane 3–1)" in w for w in build.warnings)


def test_sketch_has_no_palette_and_settings_colors(repo_config: AppConfig, tmp_path: Path) -> None:
    page = _page(tmp_path / "p.png")
    settings = repo_config.settings.cover
    build = build_cover(_geometry(), settings, page, [page] * 3, "Dino", "", title_color="palette")
    assert build.palette == [] and build.title_colors is not None
    assert build.title_colors.source == "config"
    assert not any("tytuł" in w and "kolor" in w for w in build.warnings)


# --- Miniaturka i QA -------------------------------------------------------------------------


def test_thumbnail_keeps_proportions() -> None:
    thumb = thumbnail(Image.new("RGB", (2550, 3300), "white"), 160)
    assert thumb.size == (160, 207)


def test_qa_gets_the_thumbnail_below_the_cover() -> None:
    responder = CoverVision()
    vision = FakeVisionProvider(responder)
    cover = Image.new("RGB", (400, 200), "white")
    thumb = Image.new("RGB", (160, 160), "red")
    text = qa_instructions("T", "", False, False, None, thumbnail_px=160)
    assert "- thumbnail:" in text and "160 pixels wide" in text
    assert "- thumbnail:" not in qa_instructions("T", "", False, False, None)
    result, _ = check_cover(vision, cover, text, thumb)
    assert result.passed
    with Image.open(io.BytesIO(responder.images[-1])) as img:
        assert img.size == (400, 200 + 160 + 2 * THUMBNAIL_GAP_PX)
        assert img.convert("RGB").getpixel((200, 200 + THUMBNAIL_GAP_PX + 80)) == (255, 0, 0)


# --- CLI ---------------------------------------------------------------------------------------


@dataclass
class PaletteProvider(ColoringProvider):
    """Przód: niebo i czerwony rysunek; tył dorysowany jak w `ColoringProvider`."""

    def generate(self, req: ImageRequest) -> ImageResult:
        if req.mask is not None:
            return super().generate(req)
        self.requests.append(req)
        assert req.reference_image is not None
        with Image.open(io.BytesIO(req.reference_image)) as ref:
            colored = _sky_and_red(ref)
        usage = Usage(input_tokens=10, output_tokens=100)
        return ImageResult(_png(colored), colored.width, colored.height, usage)


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch) -> CoverVision:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    responder = CoverVision()
    vision = FakeVisionProvider(responder)
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    assert main([*GENERATE, "--pages", "6"]) == ExitCode.OK
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: PaletteProvider())
    return responder


def _cover() -> dict[str, Any]:
    data = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    cover = data["cover"]
    assert isinstance(cover, dict)
    return cover


def test_cover_records_palette_title_colors_and_thumbnail(
    book: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["cover", ARG, "--no-select-pages", "--qa"]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "Kolory tytułu z grafiki: tytuł #D22328" in out
    assert "Paleta przodu (2)" in out and "thumb.png (miniaturka jak w wynikach Amazona)" in out
    cover = _cover()
    assert cover["title_colors"]["source"] == "palette"
    assert cover["title_colors"]["title"] == list(RED)
    assert {tuple(c["rgb"]) for c in cover["palette"]} == {SKY, RED}
    assert cover["title_width"] == pytest.approx(0.8, abs=0.04)
    assert cover["files"]["thumb"] == "cover/thumb.png"
    with Image.open(BOOK / "cover" / "thumb.png") as thumb:
        assert thumb.width == 160
    with Image.open(io.BytesIO(book.images[-1])) as qa_image:  # QA: okładka i miniaturka
        assert qa_image.height > qa_image.width / 2 + 160


def test_title_color_flag_and_book_file(book: CoverVision, tmp_path: Path) -> None:
    assert main(["cover", ARG, "--no-select-pages", "--title-color", "config"]) == 0
    assert _cover()["title_colors"] == {
        "title": [255, 255, 255],
        "subtitle": [255, 230, 120],
        "source": "config",
        "title_delta_e": None,
        "title_share": None,
    }
    path = tmp_path / "ksiazka.yaml"
    path.write_text("cover:\n  title_color: config\n", encoding="utf-8")
    assert main(["cover", ARG, "--no-select-pages", "--config-file", str(path)]) == 0
    assert _cover()["title_colors"]["source"] == "config"


def test_unknown_title_color_stops_before_any_api_call(
    book: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["cover", ARG, "--title-color", "gold"]) == ExitCode.VALIDATION_ERROR
    assert "--title-color: nieznana wartość 'gold'" in capsys.readouterr().err
    assert book.calls == []
