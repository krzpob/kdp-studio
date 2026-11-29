"""FR-15: pas na grzbiecie, gdy żadna próba tyłu nie przejdzie kontroli styku (#67)."""

from __future__ import annotations

import io
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import (
    AppConfig,
    ConfigError,
    CoverSettings,
    KdpCover,
    SpineBandSettings,
    load_config,
)
from kdp_studio.pipeline.cmyk import NaiveConverter, print_delta_e
from kdp_studio.pipeline.cover import CoverBuild, CoverError, build_cover, check_placements
from kdp_studio.pipeline.cover_back import BackPainter
from kdp_studio.pipeline.cover_band import (
    RGB,
    SpineBand,
    choose_band,
    front_palette,
    overlap_problem,
)
from kdp_studio.pipeline.cover_geometry import CoverGeometry
from kdp_studio.pipeline.cover_vision import qa_instructions
from kdp_studio.providers.base import ImageRequest, ImageResult, Usage
from kdp_studio.providers.fake import FakeImageProvider, FakeVisionProvider
from tests.conftest import ConfigDirFactory, CoverVision, fake_settings
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)

GENERATE = ["generate", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
BOOK = Path("output/dinozaury_przedszkole_kawaii_letter")
SKY = (120, 180, 240)
SAND = (235, 215, 170)
RED = (200, 30, 40)
GREEN = (50, 150, 60)
GRAY = (128, 128, 128)


def _geometry(pages: int = 62, dpi: int = 300) -> CoverGeometry:
    return CoverGeometry(
        trim_in=(8.5, 8.5), pages_in_book=pages, kdp=KdpCover(), key_margin_in=0.375, dpi=dpi
    )


def _settings(config: AppConfig, **band: Any) -> CoverSettings:
    return config.settings.cover.model_copy(
        update={"spine_band": SpineBandSettings(enabled=True, **band)}
    )


# --- Geometria ---------------------------------------------------------------------------


@pytest.mark.parametrize("pages", [24, 62, 104, 300])
@pytest.mark.parametrize("dpi", [100, 300])
def test_band_overlaps_both_sides_equally(pages: int, dpi: int) -> None:
    geometry = _geometry(pages, dpi)
    left, top, right, bottom = geometry.spine_band_px(0.125)
    back_fold, _, front_fold, _ = geometry.px(geometry.spine_panel)
    assert back_fold - left == right - front_fold == int(0.125 * dpi)
    assert (top, bottom) == (0, geometry.size_px[1])  # cała wysokość ze spadem
    # Pas kończy się przed strefą bezpieczną tekstu i polem kodu kreskowego.
    assert right <= geometry.px(geometry.live_front)[0]
    assert left >= geometry.px(geometry.live_back)[2]
    assert left >= geometry.px(geometry.barcode)[2]


def test_too_wide_overlap_is_reported(repo_config: AppConfig) -> None:
    kdp = repo_config.settings.kdp_cover
    assert overlap_problem(kdp, repo_config.settings.cover) is None
    problem = overlap_problem(kdp, _settings(repo_config, overlap_in=0.2))
    assert problem is not None and 'najwyżej 0.125"' in problem


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("barcode", "pas na grzbiecie wchodzi w pole kodu kreskowego"),
        ("title", "pas na grzbiecie zasłania title"),
        ("thumbnail_1", "pas na grzbiecie zasłania thumbnail_1"),
    ],
)
def test_check_placements_rejects_band_over_content(
    name: str, message: str, repo_config: AppConfig
) -> None:
    geometry = _geometry()
    front, back = geometry.px(geometry.key_front), geometry.px(geometry.key_back)
    build = CoverBuild(layers=None)  # type: ignore[arg-type]
    build.placements["spine_band"] = geometry.spine_band_px(0.5)
    if name == "title":
        build.placements["title"] = (front[0], front[1], front[0] + 50, front[1] + 50)
    elif name == "thumbnail_1":
        build.placements[name] = (back[2] - 50, back[1], back[2], back[1] + 50)
    with pytest.raises(CoverError, match=message):
        check_placements(build, geometry)
    build.placements["spine_band"] = geometry.spine_band_px(0.125)
    check_placements(build, geometry)


# --- Wybór koloru ------------------------------------------------------------------------


def _panels(
    geometry: CoverGeometry,
    patches: dict[RGB, float],
    front_rgb: RGB = SKY,
    back_rgb: RGB = SAND,
) -> tuple[np.ndarray, np.ndarray]:
    """(przód, tył z grzbietem): jednolite tło, na środku przodu kolorowe plamy zajmujące
    podany ułamek całego przodu."""
    left, _, right, height = geometry.px(geometry.front_panel)
    front = np.full((height, right - left, 3), front_rgb, np.uint8)
    back = np.full((height, left, 3), back_rgb, np.uint8)
    y = height // 10
    for rgb, share in patches.items():
        rows = round(height * share / 0.5)
        front[y : y + rows, front.shape[1] // 4 : front.shape[1] * 3 // 4] = rgb
        y += rows + 5
    return front, back


def _no_change(colors: Sequence[RGB]) -> list[float]:
    return [0.0] * len(colors)


def _choose(
    config: AppConfig,
    patches: dict[RGB, float],
    print_delta: Any = _no_change,
    front_rgb: RGB = SKY,
    **band: Any,
) -> SpineBand | None:
    geometry = _geometry(dpi=100)
    front, back = _panels(geometry, patches, front_rgb)
    rect = geometry.spine_band_px(0.125)
    return choose_band(front, back, rect, 5, _settings(config, **band), print_delta)


def test_palette_keeps_real_colors_and_skips_outlines() -> None:
    pixels = np.array([SKY] * 60 + [RED] * 30 + [(5, 5, 5)] * 50 + [(202, 32, 42)] * 5)
    colors = front_palette(pixels.astype(np.uint8))
    assert tuple(colors[0]) == SKY
    assert len(colors) == 2  # bliska czerwień w tej samej grupie, kontury pominięte
    assert np.abs(colors[1] - np.array(RED)).max() <= 2
    assert front_palette(np.zeros((10, 3), np.uint8)).shape == (0, 3)


def test_red_from_the_cover_wins_over_a_larger_color(repo_config: AppConfig) -> None:
    band = _choose(repo_config, {GREEN: 0.2, RED: 0.05})
    assert band is not None
    assert (band.rgb, band.source) == (RED, "palette")
    assert band.share == pytest.approx(0.025, abs=0.003)  # 5% przodu to ok. 2,5% okładki
    assert band.delta_e > 25 and band.print_delta_e == 0


def test_preferred_hue_comes_from_settings(repo_config: AppConfig) -> None:
    band = _choose(repo_config, {GREEN: 0.1, RED: 0.1}, hue="green")
    assert band is not None and band.rgb == GREEN


def test_without_red_the_most_saturated_color_wins(repo_config: AppConfig) -> None:
    band = _choose(repo_config, {GRAY: 0.2, GREEN: 0.05})
    assert band is not None and band.rgb == GREEN


def test_dull_red_does_not_count_as_red(repo_config: AppConfig) -> None:
    brick = (130, 95, 92)  # odcień czerwony, ale prawie szary
    band = _choose(repo_config, {brick: 0.1, GREEN: 0.1})
    assert band is not None and band.rgb == GREEN


def test_color_must_be_frequent_enough(repo_config: AppConfig) -> None:
    patches = {RED: 0.01, GREEN: 0.1}  # 1% przodu to ok. 0,5% okładki
    band = _choose(repo_config, patches)
    assert band is not None and band.rgb == GREEN
    band = _choose(repo_config, patches, min_share=0.003)
    assert band is not None and band.rgb == RED


def test_color_must_differ_from_both_edges(repo_config: AppConfig) -> None:
    # Czerwony przód: pas w tym kolorze zlałby się z lewą krawędzią przodu.
    band = _choose(repo_config, {GREEN: 0.1}, front_rgb=RED)
    assert band is not None and band.rgb == GREEN
    # Kolor tyłu (SAND) jest też na przodzie, ale nie odróżnia się od prawej krawędzi tyłu.
    assert _choose(repo_config, {SAND: 0.2}) is None


def test_color_must_survive_print(repo_config: AppConfig) -> None:
    limit = repo_config.settings.cover.cmyk.gamut_warn_delta_e

    def red_changes(colors: Sequence[RGB]) -> list[float]:
        return [limit + 1 if rgb == RED else 1.0 for rgb in colors]

    band = _choose(repo_config, {RED: 0.1, GREEN: 0.1}, red_changes)
    assert band is not None and band.rgb == GREEN and band.print_delta_e == 1.0
    assert _choose(repo_config, {RED: 0.1}, red_changes) is None


def test_no_candidate_means_no_band(repo_config: AppConfig) -> None:
    assert _choose(repo_config, {}) is None  # sam kolor tła
    assert _choose(repo_config, {}, front_rgb=(0, 0, 0)) is None  # pusta paleta


def test_manual_color_overrides_every_condition(repo_config: AppConfig) -> None:
    band = _choose(repo_config, {RED: 0.1}, lambda colors: [50.0], color_rgb=SKY)
    assert band is not None
    assert (band.rgb, band.source, band.print_delta_e) == (SKY, "config", 50.0)
    assert band.delta_e == pytest.approx(0, abs=0.01) and band.share > 0.3


def test_print_delta_uses_converter_and_ink_limit() -> None:
    same = print_delta_e([RED, GREEN], NaiveConverter(), 300)
    assert len(same) == 2 and max(same) < 3
    limited = print_delta_e([RED], NaiveConverter(), 100)
    assert limited[0] > same[0]
    assert print_delta_e([], NaiveConverter(), 300) == []


@pytest.mark.parametrize("band", [{"hue": "czerwony"}, {"color_rgb": [0, 0, 300]}, {"x": 1}])
def test_bad_band_settings_are_config_errors(
    band: dict[str, Any], config_dir: ConfigDirFactory
) -> None:
    settings = fake_settings()
    settings["cover"]["spine_band"] = band
    with pytest.raises(ConfigError, match="spine_band"):
        load_config(config_dir(settings=settings))


def test_band_is_off_by_default(repo_config: AppConfig) -> None:
    band = repo_config.settings.cover.spine_band
    assert band == SpineBandSettings() and not band.enabled


# --- Malowanie tyłu i złożenie okładki ---------------------------------------------------


def _png(rgb: RGB) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 64), rgb).save(buffer, format="PNG")
    return buffer.getvalue()


class Backs:
    """Model obrazu dla tyłu: kolejne próby w podanych kolorach."""

    name = "fake"
    model = "fake-image"

    def __init__(self, *colors: RGB) -> None:
        self.colors = list(colors)

    def supported_aspects(self) -> list[str]:
        return ["1:1"]

    def generate(self, req: ImageRequest) -> ImageResult:
        return ImageResult(_png(self.colors.pop(0)), 64, 64, Usage())


def _painter(
    config: AppConfig, tmp_path: Path, backs: Backs, band: SpineBand | None, **settings: Any
) -> tuple[BackPainter, list[tuple[int, ...]]]:
    """(BackPainter bez dorysowania, kolory tyłu z wywołań wyboru pasa)."""
    calls: list[tuple[int, ...]] = []

    def choose(front: np.ndarray, back: np.ndarray) -> SpineBand | None:
        calls.append(tuple(int(v) for v in back[0, -1]))  # tył jeszcze niewygładzony
        return band

    painter = BackPainter(
        provider=backs,
        quality="low",
        style="kawaii",
        settings=_settings(config).model_copy(update={"outpaint": False, **settings}),
        geometry=_geometry(dpi=100),
        raw_dir=tmp_path,
        choose_band=choose,
    )
    return painter, calls


def _front() -> Image.Image:
    left, _, right, bottom = _geometry(dpi=100).px(_geometry(dpi=100).front_panel)
    return Image.new("RGB", (right - left, bottom), SKY)


def test_band_replaces_blending_only_after_all_tries_failed(
    repo_config: AppConfig, tmp_path: Path
) -> None:
    band = SpineBand(RED, "palette", 0.03, 60.0, 2.0)
    painter, calls = _painter(repo_config, tmp_path, Backs(SAND, SAND, SAND), band)
    back = np.asarray(painter(_front()))
    assert painter.attempts == 3 and calls == [SAND] and painter.band == band
    assert tuple(back[100, -1]) == SAND  # bez wygładzenia w kolor przodu
    (warning,) = painter.warnings
    assert warning.startswith("styk niezgodny po 3 próbach: ΔE ")
    assert "grzbiet zakryty pasem w kolorze #C81E28" in warning

    painter, calls = _painter(repo_config, tmp_path, Backs(SAND, SKY), band)
    painter(_front())
    assert painter.attempts == 2 and calls == [] and painter.band is None
    assert painter.warnings == []


def test_no_color_for_band_falls_back_to_blending(repo_config: AppConfig, tmp_path: Path) -> None:
    painter, calls = _painter(repo_config, tmp_path, Backs(SAND), None, max_retries=0)
    back = np.asarray(painter(_front()))
    assert calls == [SAND] and painter.band is None
    assert tuple(back[100, -1]) == SKY  # wygładzone
    assert "styk grzbietu z przodem po 1 próbie" in painter.warnings[0]
    assert "pas na grzbiecie nie powstał" in painter.warnings[1]


def test_weak_manual_color_warns(repo_config: AppConfig, tmp_path: Path) -> None:
    band = SpineBand(SKY, "config", 0.5, 3.0, 20.0)
    painter, _ = _painter(repo_config, tmp_path, Backs(SAND), band, max_retries=0)
    painter(_front())
    assert "słabo odróżnia się od tła (ΔE 3" in painter.warnings[1]
    assert "zmieni się w druku (ΔE 20)" in painter.warnings[2]


def _build(
    config: AppConfig, tmp_path: Path, band: SpineBand | None, pages: int
) -> tuple[CoverBuild, CoverGeometry]:
    page = tmp_path / "p.png"
    img = Image.new("L", (300, 300), 255)
    ImageDraw.Draw(img).ellipse((50, 50, 250, 250), outline=0, width=6)
    img.save(page)
    geometry = _geometry(pages)
    build = build_cover(
        geometry, _settings(config), page, [page] * 3, "Dino", "For Kids",
        colorize=lambda sketch: Image.new("RGB", sketch.size, SKY),
        paint_back=lambda front: Image.new("RGB", (10, 10), SAND),
        spine_band=lambda: band,
    )  # fmt: skip
    return build, geometry


@pytest.mark.parametrize("pages", [24, 120])
def test_band_is_drawn_over_spine_and_both_overlaps(
    pages: int, repo_config: AppConfig, tmp_path: Path
) -> None:
    band = SpineBand(RED, "palette", 0.03, 60.0, 2.0)
    build, geometry = _build(repo_config, tmp_path, band, pages)
    left, top, right, bottom = build.placements["spine_band"]
    assert (left, top, right, bottom) == geometry.spine_band_px(0.125)
    color = np.asarray(build.layers.color)
    assert (color[:, left:right] == RED).all()  # od spadu do spadu
    assert tuple(color[0, left - 1]) == SAND and tuple(color[0, right]) == SKY
    assert build.spine_band == band
    if pages == 24:
        assert not build.spine_text and build.spine_contrast is None
        return
    x0, y0, x1, y1 = build.placements["spine_text"]
    assert left < x0 and x1 < right
    assert (np.asarray(build.layers.black)[y0:y1, x0:x1] == 0).any()  # tekst K100 nad pasem
    assert build.spine_contrast == pytest.approx(3.7, abs=0.2)
    assert not any("tekstu grzbietu" in w for w in build.warnings)


def test_dark_band_warns_about_spine_text(repo_config: AppConfig, tmp_path: Path) -> None:
    band = SpineBand((90, 10, 20), "config", 0.0, 60.0, 2.0)
    build, _ = _build(repo_config, tmp_path, band, 120)
    assert any("słaby kontrast tekstu grzbietu z pasem #5A0A14" in w for w in build.warnings)


def test_no_band_leaves_the_cover_alone(repo_config: AppConfig, tmp_path: Path) -> None:
    build, _ = _build(repo_config, tmp_path, None, 120)
    assert "spine_band" not in build.placements
    assert build.spine_band is None and build.spine_contrast is None


def test_qa_knows_the_band_is_intended() -> None:
    plain = qa_instructions("Dino", "", False, False, None)
    assert "band over the spine" not in plain and "intended. A typical" in plain
    banded = qa_instructions("Dino", "", False, False, None, spine_band=True)
    assert "band over the spine is intended too" in banded


# --- CLI ---------------------------------------------------------------------------------


class MismatchedCover:
    """Strony z FakeImageProvider; przód z czerwoną plamą, każdy tył w innym kolorze tła."""

    name = "fake"
    model = "fake-image"

    def __init__(self) -> None:
        self.pages = FakeImageProvider()

    def supported_aspects(self) -> list[str]:
        return self.pages.supported_aspects()

    def generate(self, req: ImageRequest) -> ImageResult:
        if req.reference_image is None:
            return self.pages.generate(req)
        if req.mask is not None:  # dorysowanie tyłu
            return ImageResult(_png(SAND), 64, 64, Usage())
        with Image.open(io.BytesIO(req.reference_image)) as img:
            sketch = np.asarray(img.convert("L"))
        color = np.full((*sketch.shape, 3), SKY, np.uint8)
        height, width = sketch.shape
        color[height // 2 : height * 3 // 4, width // 4 : width * 3 // 4] = RED
        color[sketch < 128] = 0
        buffer = io.BytesIO()
        Image.fromarray(color).save(buffer, format="PNG")
        return ImageResult(buffer.getvalue(), width, height, Usage())


@pytest.fixture
def mismatched(monkeypatch: pytest.MonkeyPatch) -> CoverVision:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    responder = CoverVision()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: MismatchedCover())
    monkeypatch.setattr(
        cli, "create_vision_provider", lambda name, model: FakeVisionProvider(responder)
    )
    return responder


def _cover() -> dict[str, Any]:
    data = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data["cover"], dict)
    return dict(data["cover"])


def test_cover_flag_draws_band_and_records_it(
    mismatched: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*GENERATE, "--pages", "6"]) == ExitCode.OK
    run = ["cover", str(BOOK), "--no-select-pages"]
    assert main(run) == ExitCode.OK  # domyślnie samo wygładzenie
    captured = capsys.readouterr()
    assert "przejście wygładzone" in captured.err and "Pas na grzbiecie" not in captured.out
    assert _cover()["spine_band"] is None

    assert main([*run, "--spine-band", "--qa"]) == ExitCode.OK
    captured = capsys.readouterr()
    assert "styk niezgodny po 3 próbach" in captured.err
    assert "Pas na grzbiecie: #C81E28 (kolor z przodu, " in captured.out
    cover = _cover()
    band = cover["spine_band"]
    assert band["rgb"] == list(RED) and band["source"] == "palette"
    assert band["share"] > 0.01 and band["delta_e"] >= 25 and band["overlap_in"] == 0.125
    assert band["width_in"] == pytest.approx(cover["geometry"]["spine_in"] + 0.25, abs=1e-5)
    assert band["text_contrast"] is None  # za mało stron na tekst grzbietu
    left, _, right, _ = cover["placements"]["spine_band"]
    with Image.open(BOOK / "cover" / "cover.png") as img:
        assert img.convert("RGB").getpixel(((left + right) // 2, 40)) == RED
    assert cover["back"]["seam_passed"] is False
    assert mismatched.calls == ["qa"]


def test_setting_and_flag_order(
    mismatched: CoverVision, config_dir: ConfigDirFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = fake_settings()
    settings["cover"]["spine_band"] = {"enabled": True, "color_rgb": [10, 120, 60]}
    config_dir(settings=settings)
    assert main([*GENERATE, "--pages", "6", "--cover"]) == ExitCode.OK
    band = _cover()["spine_band"]
    assert band["rgb"] == [10, 120, 60] and band["source"] == "config"
    assert "kolor z cover.spine_band.color_rgb" in capsys.readouterr().out
    run = ["cover", str(BOOK), "--no-select-pages"]
    assert main([*run, "--no-spine-band"]) == ExitCode.OK
    assert _cover()["spine_band"] is None


def test_generate_flag_and_book_file(
    mismatched: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*GENERATE, "--pages", "6", "--cover", "--spine-band"]) == ExitCode.OK
    assert _cover()["spine_band"]["rgb"] == list(RED)
    data = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    assert data["input"]["cover"]["spine_band"] is True

    Path("off.yaml").write_text("cover:\n  spine_band: false\n", encoding="utf-8")
    Path("on.yaml").write_text("cover:\n  spine_band: true\n", encoding="utf-8")
    run = ["cover", str(BOOK), "--no-select-pages", "--config-file"]
    assert main([*run, "off.yaml"]) == ExitCode.OK
    assert _cover()["spine_band"] is None
    assert main([*run, "on.yaml"]) == ExitCode.OK
    assert _cover()["spine_band"] is not None
    assert main([*run, "on.yaml", "--no-spine-band"]) == ExitCode.OK  # flaga ponad plikiem
    assert _cover()["spine_band"] is None


def test_generate_band_without_cover_warns(
    mismatched: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*GENERATE, "--pages", "6", "--spine-band"]) == ExitCode.OK
    assert "--spine-band działa tylko z okładką (--cover)" in capsys.readouterr().err


def test_too_wide_overlap_stops_before_any_api_call(
    mismatched: CoverVision, config_dir: ConfigDirFactory, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = fake_settings()
    settings["cover"]["spine_band"] = {"overlap_in": 0.3}
    config_dir(settings=settings)
    run = [*GENERATE, "--pages", "6", "--cover"]
    assert main([*run, "--spine-band"]) == ExitCode.VALIDATION_ERROR
    assert "cover.spine_band.overlap_in" in capsys.readouterr().err
    assert not BOOK.exists()
    assert main(run) == ExitCode.OK  # bez pasa zakładka nie ma znaczenia
