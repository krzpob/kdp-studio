"""FR-15 etap 2: kolorowanie przodu modelem, kontury 300 DPI, tytuł i czytelność."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import numpy as np
import pytest
from PIL import Image, ImageDraw

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, KdpCover
from kdp_studio.models import BookSpec
from kdp_studio.pipeline import cover as cover_module
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.cover import (
    CoverError,
    CoverLayers,
    apply_front_color,
    build_cover,
    contour_match,
    contrast_ratio,
    front_sketch,
    place_front_art,
)
from kdp_studio.pipeline.cover_front import (
    CoverBudgetError,
    CoverColorError,
    FrontColorizer,
    color_prompt,
    model_aspect,
    reference_png,
    title_band_edges,
)
from kdp_studio.pipeline.cover_geometry import CoverGeometry
from kdp_studio.providers.base import ImageRequest, ImageResult, ProviderError, Usage
from kdp_studio.providers.fake import FakeVisionProvider
from tests.conftest import FAKE_PRICES, CoverVision
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)

GENERATE = ["generate", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
BOOK = Path("output/dinozaury_przedszkole_kawaii_letter")
ARG = str(BOOK)


def _geometry(trim: tuple[float, float] = (8.5, 8.5), pages: int = 62) -> CoverGeometry:
    return CoverGeometry(
        trim_in=trim, pages_in_book=pages, kdp=KdpCover(), key_margin_in=0.375, dpi=100
    )


def _page(path: Path) -> Path:
    img = Image.new("L", (600, 600), 255)
    draw = ImageDraw.Draw(img)
    draw.ellipse((100, 100, 500, 500), outline=0, width=10)
    draw.line((150, 300, 450, 300), fill=0, width=10)
    img.save(path)
    return path


def _tinted(sketch: Image.Image) -> Image.Image:
    """„Model”, który koloruje tło na niebiesko i zostawia kontury na miejscu."""
    gray = np.asarray(sketch.convert("L"), dtype=np.float64)[..., None] / 255
    sky = np.array([110.0, 170.0, 240.0])
    return Image.fromarray((gray * sky).astype(np.uint8), mode="RGB")


def _png(img: Image.Image) -> bytes:
    buffer = io.BytesIO()
    img.save(buffer, format="PNG")
    return buffer.getvalue()


def _outpainted(canvas_png: bytes, mask_png: bytes) -> bytes:
    """Płótno z wypełnionym miejscem pod przezroczystą maską (kolor pierwszej kolumny pasa
    przodu w każdym wierszu), jak idealne dorysowanie."""
    with Image.open(io.BytesIO(canvas_png)) as canvas, Image.open(io.BytesIO(mask_png)) as mask:
        pixels = np.asarray(canvas.convert("RGB")).copy()
        empty = np.asarray(mask.convert("RGBA"))[:, :, 3] == 0
    split = int(empty[0].sum())
    pixels[:, :split] = pixels[:, split : split + 1]
    return _png(Image.fromarray(pixels))


@dataclass
class ColoringProvider:
    """Odpowiada pokolorowaną referencją; `fail` i `junk` symulują błędy."""

    fail: list[ProviderError | None] = field(default_factory=list)
    junk: bool = False
    name: str = "fake"
    model: str = "fake-image"
    requests: list[ImageRequest] = field(default_factory=list)

    def supported_aspects(self) -> list[str]:
        return ["1:1", "3:4"]

    def generate(self, req: ImageRequest) -> ImageResult:
        self.requests.append(req)
        error = self.fail[len(self.requests) - 1] if len(self.requests) <= len(self.fail) else None
        if error is not None:
            raise error
        usage = Usage(input_tokens=10, output_tokens=100)
        if self.junk:
            return ImageResult(b"not a png", 1, 1, usage)
        assert req.reference_image is not None
        if req.mask is not None:  # dorysowanie tyłu: puste miejsce w kolorze krawędzi przodu
            return ImageResult(_outpainted(req.reference_image, req.mask), 64, 48, usage)
        with Image.open(io.BytesIO(req.reference_image)) as ref:
            if req.prompt.startswith("Paint the back cover"):  # tło tyłu w kolorze krawędzi przodu
                edge = np.median(np.asarray(ref.convert("RGB"))[:, :4].reshape(-1, 3), axis=0)
                colored = Image.new("RGB", (64, 48), tuple(int(v) for v in edge))
            else:
                colored = _tinted(ref)
        return ImageResult(_png(colored), colored.width, colored.height, usage)


# --- Kolorowanie -------------------------------------------------------------------------


def test_model_aspect_picks_closest() -> None:
    aspects = ["1:1", "3:4", "4:3"]
    assert model_aspect((863, 875), aspects) == "1:1"  # kwadrat ze spadem
    assert model_aspect((863, 1125), aspects) == "3:4"  # letter ze spadem


def test_reference_png_has_model_aspect() -> None:
    data = reference_png(Image.new("RGB", (863, 1125), "white"), "3:4")
    with Image.open(io.BytesIO(data)) as img:
        assert img.size == (1024, 1365)


def test_color_prompt_has_style_and_no_text(repo_config: AppConfig) -> None:
    spec = BookSpec(
        theme="T", age="przedszkole", style="kawaii", format="square", pages=3,
        front_matter_pages=2,
    )  # fmt: skip
    prompt = color_prompt(spec, repo_config)
    assert "Keep every black outline exactly where it is" in prompt
    assert "No text, no letters, no title" in prompt
    assert prompt.splitlines()[-1].startswith("Style of the book: ")
    # Kontury nie mówią, czy brzeg jest pod śniegiem: scena strony idzie do promptu.
    full = color_prompt(
        spec,
        repo_config,
        "A unicorn pony stands on a snowy shore near winter waves and a patch of ice.",
    )
    assert full.splitlines()[-1].startswith(
        "The picture shows: A unicorn pony stands on a snowy shore near winter waves and a "
        "patch of ice. Choose colors that fit this description"
    )
    assert "title:" not in full.lower()  # tytuł w prompcie model wpisał na przód


def _colorizer(
    tmp_path: Path, repo_config: AppConfig, provider: ColoringProvider, **kwargs: Any
) -> FrontColorizer:
    return FrontColorizer(
        provider=provider,
        quality="low",
        prompt="color it",
        settings=repo_config.settings.cover,
        raw_dir=tmp_path / "raw",
        **kwargs,
    )


def test_colorizer_sends_reference_and_keeps_raw(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = ColoringProvider()
    spent: list[Usage] = []
    colorizer = _colorizer(tmp_path, repo_config, provider, spend=spent.append)
    result = colorizer(Image.new("RGB", (863, 875), "white"))
    assert result.mode == "RGB"
    (req,) = provider.requests
    assert (req.aspect, req.quality, req.prompt) == ("1:1", "low", "color it")
    assert req.reference_image is not None
    assert (tmp_path / "raw" / "front_sketch.png").is_file()
    assert [p.name for p in colorizer.raw_files] == ["front_color_try1.png"]
    assert spent == [Usage(input_tokens=10, output_tokens=100)]
    assert colorizer.attempts == 1


def _band_sketch() -> Image.Image:
    """Szkic przodu z pustym pasem na tytuł u góry i rysunkiem niżej."""
    sketch = Image.new("RGB", (863, 875), "white")
    ImageDraw.Draw(sketch).rectangle((200, 350, 660, 800), outline="black", width=6)
    return sketch


def _with_band_text(text: bool) -> Image.Image:
    img = Image.new("RGB", (512, 512), (120, 180, 240))
    if text:  # „napis” modelu: dużo ostrych krawędzi nad rysunkiem
        draw = ImageDraw.Draw(img)
        for x in range(40, 470, 22):
            draw.rectangle((x, 40, x + 12, 120), fill=(20, 30, 90), outline="white", width=3)
    return img


@dataclass
class _Sequence:
    images: list[Image.Image]
    name: str = "fake"
    model: str = "fake-image"
    requests: list[ImageRequest] = field(default_factory=list)

    def supported_aspects(self) -> list[str]:
        return ["1:1"]

    def generate(self, req: ImageRequest) -> ImageResult:
        self.requests.append(req)
        img = self.images[len(self.requests) - 1]
        return ImageResult(_png(img), img.width, img.height, Usage(output_tokens=100))


def test_title_band_edges_see_model_text() -> None:
    sketch = _band_sketch()
    assert title_band_edges(sketch, _with_band_text(False)) < 0.01
    assert title_band_edges(sketch, _with_band_text(True)) > 0.03
    assert title_band_edges(Image.new("RGB", (100, 100), "black"), _with_band_text(True)) == 0


def test_colorizer_retries_text_in_title_band(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = _Sequence([_with_band_text(True), _with_band_text(False)])
    colorizer = _colorizer(tmp_path, repo_config, cast(ColoringProvider, provider))
    colorizer(_band_sketch())
    assert colorizer.attempts == 2 and not colorizer.warnings
    assert "napis albo obiekt w pasie tytułu" in colorizer.errors[0]
    assert colorizer.band_edges[0] > 0.03 and colorizer.band_edges[1] < 0.01


def test_colorizer_keeps_cleanest_try_with_warning(tmp_path: Path, repo_config: AppConfig) -> None:
    noisy = _with_band_text(True)
    lighter = noisy.copy()
    ImageDraw.Draw(lighter).rectangle((0, 0, 512, 80), fill=(120, 180, 240))  # pół napisu
    provider = _Sequence([noisy, lighter, noisy])
    colorizer = _colorizer(tmp_path, repo_config, cast(ColoringProvider, provider))
    result = colorizer(_band_sketch())
    assert colorizer.attempts == 3
    assert np.array_equal(np.asarray(result), np.asarray(lighter.convert("RGB")))
    assert "w pasie tytułu przodu zostało coś z modelu" in colorizer.warnings[0]


def test_colorizer_retries_non_fatal_errors(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = ColoringProvider(fail=[ProviderError("moderacja", fatal=False)])
    colorizer = _colorizer(tmp_path, repo_config, provider)
    colorizer(Image.new("RGB", (100, 100), "white"))
    assert colorizer.attempts == 2 and colorizer.errors == ["moderacja"]


def test_colorizer_gives_up(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = ColoringProvider(fail=[ProviderError("moderacja", fatal=False)] * 3)
    with pytest.raises(CoverColorError, match="moderacja"):
        _colorizer(tmp_path, repo_config, provider)(Image.new("RGB", (100, 100), "white"))
    assert len(provider.requests) == 3


def test_colorizer_fatal_error_propagates(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = ColoringProvider(fail=[ProviderError("zły klucz", fatal=True)])
    with pytest.raises(ProviderError, match="zły klucz"):
        _colorizer(tmp_path, repo_config, provider)(Image.new("RGB", (100, 100), "white"))


def test_colorizer_stops_over_budget(tmp_path: Path, repo_config: AppConfig) -> None:
    provider = ColoringProvider(junk=True)
    spent: list[Usage] = []
    colorizer = _colorizer(
        tmp_path, repo_config, provider, spend=spent.append, over_budget=lambda: bool(spent)
    )
    with pytest.raises(CoverBudgetError):
        colorizer(Image.new("RGB", (100, 100), "white"))
    assert len(provider.requests) == 1


# --- Kontury, tytuł, czytelność --------------------------------------------------------------


def test_contour_match_detects_shift() -> None:
    art = np.zeros((100, 100), dtype=bool)
    art[50, 10:90] = True
    same = Image.new("L", (100, 100), 255)
    ImageDraw.Draw(same).line((10, 50, 89, 50), fill=0, width=1)
    shifted = Image.new("L", (100, 100), 255)
    ImageDraw.Draw(shifted).line((10, 70, 89, 70), fill=0, width=1)
    assert contour_match(art, same, 2) == 1.0
    assert contour_match(art, shifted, 2) == 0.0


def _layers_with_art(repo_config: AppConfig, tmp_path: Path) -> tuple[CoverLayers, CoverGeometry]:
    geometry = _geometry()
    layers = CoverLayers.blank(geometry.size_px)
    with Image.open(_page(tmp_path / "p.png")) as page:
        place_front_art(layers, geometry, repo_config.settings.cover, page.convert("L"))
    return layers, geometry


def test_aligned_color_keeps_k100_contours(repo_config: AppConfig, tmp_path: Path) -> None:
    layers, geometry = _layers_with_art(repo_config, tmp_path)
    colored = _tinted(front_sketch(layers, geometry))
    match, overlay, register_cc = apply_front_color(
        layers, geometry, repo_config.settings.cover, colored
    )
    assert match >= 0.85 and overlay and register_cc is None  # nic do poprawiania
    rect = geometry.px(geometry.front_panel)
    assert (np.asarray(layers.black.crop(rect)) == 0).any()
    assert layers.color.getpixel((rect[0] + 2, rect[1] + 2)) != (255, 255, 255)


@pytest.mark.parametrize(
    ("zoom", "dx", "dy"),
    [(0.98, 0.03, 0.035), (0.965, 0.005, 0.06)],  # druga: jak trzecia próba kotków z 17.11
    ids=["small", "large"],
)
def test_shifted_color_is_registered_and_keeps_contours(
    repo_config: AppConfig, tmp_path: Path, zoom: float, dx: float, dy: float
) -> None:
    # Model przerysował szkic przesunięty i powiększony: program cofa to przed konturami.
    layers, geometry = _layers_with_art(repo_config, tmp_path)
    sketch = front_sketch(layers, geometry)
    tinted = _tinted(sketch)
    width, height = sketch.size
    shift = (zoom, 0, dx * width, 0, zoom, dy * height)
    shifted = tinted.transform(sketch.size, Image.Transform.AFFINE, shift)
    assert contour_match(np.asarray(sketch.convert("L")) < 128, shifted, 3) < 0.85
    match, overlay, register_cc = apply_front_color(
        layers, geometry, repo_config.settings.cover, shifted
    )
    assert match >= 0.85 and overlay
    assert register_cc is not None and register_cc > 0.5
    rect = geometry.px(geometry.front_panel)
    assert (np.asarray(layers.black.crop(rect)) == 0).any()


def test_unrelated_color_drops_overlay(repo_config: AppConfig, tmp_path: Path) -> None:
    layers, geometry = _layers_with_art(repo_config, tmp_path)
    sketch = front_sketch(layers, geometry)
    flipped = _tinted(sketch).transpose(Image.Transpose.FLIP_TOP_BOTTOM)  # inny rysunek
    match, overlay, _ = apply_front_color(layers, geometry, repo_config.settings.cover, flipped)
    assert match < 0.85 and not overlay
    rect = geometry.px(geometry.front_panel)
    assert (np.asarray(layers.black.crop(rect)) == 255).all()


def test_contrast_ratio() -> None:
    assert contrast_ratio(np.zeros(3), np.full(3, 255.0)) == pytest.approx(21, abs=0.01)
    assert contrast_ratio(np.full(3, 255.0), np.full(3, 255.0)) == pytest.approx(1)


def test_title_has_colored_fill_and_black_outline(repo_config: AppConfig, tmp_path: Path) -> None:
    page = _page(tmp_path / "p.png")
    build = build_cover(
        _geometry(), repo_config.settings.cover, page, [page] * 3, "Dino Fun", "Kids",
        colorize=_tinted,
    )  # fmt: skip
    assert build.colorized and build.contours_overlay
    left, top, right, bottom = build.placements["title"]
    black = np.asarray(build.layers.black)[top:bottom, left:right]
    color = np.asarray(build.layers.color)[top:bottom, left:right]
    fill = repo_config.settings.cover.title_fill_rgb
    letters = (black == 255) & np.all(color == fill, axis=2)
    assert letters.any() and (black == 0).any()
    assert build.title_contrast >= 3
    assert build.title_thumb_px > 0


def test_readability_warnings(repo_config: AppConfig, tmp_path: Path) -> None:
    settings = repo_config.settings.cover.model_copy(
        update={
            "title_width": 0.15,
            "title_width_min": 0.1,
            "thumbnail_min_text_px": 20,
            "title_min_contrast": 25,
        }
    )
    page = _page(tmp_path / "p.png")
    build = build_cover(_geometry(), settings, page, [page] * 3, "Dino", "")
    assert any("w miniaturze" in w for w in build.warnings)
    assert any("słaby kontrast" in w for w in build.warnings)


# --- CLI ----------------------------------------------------------------------------------


@pytest.fixture
def coloring(monkeypatch: pytest.MonkeyPatch) -> ColoringProvider:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    vision = FakeVisionProvider(CoverVision())
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    provider = ColoringProvider()
    assert main([*GENERATE, "--pages", "6"]) == ExitCode.OK
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: provider)
    return provider


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_cover_colorizes_front(
    coloring: ColoringProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _manifest()["cost_usd"]
    capsys.readouterr()
    assert main(["cover", ARG, "--image-quality", "low", "--no-select-pages"]) == ExitCode.OK
    out, err = capsys.readouterr()
    assert (
        f"Koloruję przód (fake, fake-image, jakość low, limit książki $5.00, wydano dotąd "
        f"{format_usd(before)})"
    ) in out
    assert "Przód pokolorowany (1 próba, zgodność konturów 100%, nałożone kontury 300 DPI)" in out
    assert "szerokości przodu; w miniaturze 160 px litery " in out
    # Model pokolorował wszystko na jeden niebieski: żaden kolor nie odróżnia się od tła tytułu.
    assert "Kolory tytułu z ustawień: tytuł #FFFFFF" in out
    assert "żaden kolor przodu nie nadaje się na tytuł" in err
    req, back = coloring.requests
    cover = _manifest()["cover"]
    ideas = json.loads((BOOK / "ideas.json").read_text(encoding="utf-8"))
    page = next(p for p in _manifest()["pages"] if p["name"] == cover["front_page"])
    scene = next(i["scene"] for i in ideas["pages"] if i["id"] == page["idea_id"])
    assert f"The picture shows: {scene.rstrip('.')}." in req.prompt
    assert ideas["book"]["title"] not in req.prompt and ideas["book"]["title"] not in back.prompt
    assert cover["front"]["title_band_edges"] and cover["front"]["title_band_edges"][0] <= 0.01
    assert cover["front"]["prompt"] == req.prompt
    assert req.reference_image is not None and req.aspect == "3:4"
    assert back.prompt.startswith("Extend this picture") and back.mask is not None
    data = _manifest()
    cover = data["cover"]
    front = cover["front"]
    assert (front["colorized"], front["attempts"], front["contours_overlay"]) == (True, 1, True)
    assert front["raw_files"] == ["cover/raw/front_color_try1.png"]
    assert front["quality"] == "low" and front["aspect"] == "3:4"
    price = FAKE_PRICES["fake-image"]
    image_cost = (10 * price["input_per_1m"] + 100 * price["output_per_1m"]) / 1e6
    expected = 2 * image_cost  # przód i tył z grzbietem; dorysowanie nie potrzebuje opisu przodu
    assert cover["cost_usd"] == pytest.approx(expected)
    assert data["cost_usd"] == pytest.approx(before + expected)
    assert (BOOK / "cover" / "raw" / "front_sketch.png").is_file()
    assert cover["title_width"] >= 0.7
    assert cover["title_colors"]["source"] == "config"
    assert [c["rgb"] for c in cover["palette"]] and cover["palette"][0]["share"] > 0.5
    assert cover["files"]["thumb"] == "cover/thumb.png"
    with Image.open(BOOK / "cover" / "thumb.png") as thumb:
        assert thumb.width == 160
    # Osobne `cover` pokazuje też koszt całej książki, nie tylko swój (FR-10).
    assert (
        f"Koszt okładki: {format_usd(expected)}; książka: {format_usd(before + expected)} "
        "z limitu $5.00."
    ) in out


def test_layout_error_after_coloring_keeps_the_cost(
    coloring: ColoringProvider, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Błąd układu po kolorowaniu (np. „title poza swoją strefą”): wydatek trafia do książki."""

    def misplaced(build: Any, geometry: Any) -> None:
        raise CoverError("title poza swoją strefą")

    monkeypatch.setattr(cover_module, "check_placements", misplaced)
    before = _manifest()["cost_usd"]
    capsys.readouterr()
    assert main(["cover", ARG, "--no-select-pages"]) == ExitCode.VALIDATION_ERROR
    captured = capsys.readouterr()
    assert "okładka: title poza swoją strefą" in captured.err
    data = _manifest()
    spent = data["cover"]["cost_usd"]
    assert spent > 0 and data["cover"]["status"] == "failed"
    assert data["cost_usd"] == pytest.approx(before + spent)
    assert f"książka: {format_usd(before + spent)} z limitu" in captured.out


def test_layout_error_without_spending_leaves_the_manifest(
    coloring: ColoringProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    def misplaced(build: Any, geometry: Any) -> None:
        raise CoverError("title poza swoją strefą")

    monkeypatch.setattr(cover_module, "check_placements", misplaced)
    before = _manifest()["cost_usd"]
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.VALIDATION_ERROR
    assert _manifest().get("cover") is None and _manifest()["cost_usd"] == before


def test_no_color_makes_a_sketch_without_api(
    coloring: ColoringProvider, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_provider(name: str, model: str) -> ColoringProvider:
        raise AssertionError("--no-color nie tworzy dostawcy obrazu")

    monkeypatch.setattr(cli, "create_image_provider", no_provider)
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.OK
    assert "Przód: szkic bez koloru (--no-color)." in capsys.readouterr().out
    cover = _manifest()["cover"]
    assert cover["front"]["colorized"] is False and cover["cost_usd"] == 0


def test_cover_color_failure_exits_2(
    coloring: ColoringProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    coloring.fail = [ProviderError("moderacja", fatal=False)] * 3
    assert main(["cover", ARG]) == ExitCode.PARTIAL
    assert "model nie pokolorował przodu: moderacja" in capsys.readouterr().err
    cover = _manifest()["cover"]
    assert cover["status"] == "failed" and cover["files"] is None
    assert cover["front"]["attempts"] == 3
    assert not (BOOK / "cover" / "cover.pdf").exists()


def test_cover_fatal_error_exits_4(coloring: ColoringProvider) -> None:
    coloring.fail = [ProviderError("brak środków", fatal=True)]
    assert main(["cover", ARG]) == ExitCode.PROVIDER_ERROR
    assert _manifest()["cover"]["status"] == "failed"


def test_cover_budget_exits_3(coloring: ColoringProvider) -> None:
    coloring.junk = True
    # Limit książki: to, co książka już wydała, plus mniej niż jedna grafika okładki.
    limit = f"{_manifest()['cost_usd'] + 0.001:.6f}"
    assert main(["cover", ARG, "--max-cost", limit, "--no-select-pages"]) == (
        ExitCode.BUDGET_EXCEEDED
    )
    assert len(coloring.requests) == 1
    assert "limit kosztu" in _manifest()["cover"]["error"]


def test_cover_does_not_start_when_the_book_spent_its_limit(
    coloring: ColoringProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert main(["cover", ARG, "--max-cost", "0.001", "--no-select-pages"]) == (
        ExitCode.BUDGET_EXCEEDED
    )
    assert coloring.requests == []
    assert "książka kosztowała już" in capsys.readouterr().err
    assert _manifest().get("cover") is None
