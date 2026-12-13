"""FR-24, układ `banners` (#131): moduły, tło z modelu, napisy, teksty alternatywne, plan."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml
from PIL import Image

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AplusBannerLimits, AplusBanners, AplusFan, AppConfig
from kdp_studio.models import Character
from kdp_studio.pipeline import aplus_banners as banners
from kdp_studio.pipeline.aplus_backdrop import BackdropMaker
from kdp_studio.pipeline.aplus_models import AplusCopy, BannerCopy
from kdp_studio.pipeline.aplus_text import (
    alt_description,
    apply_limits,
    banner_alt,
    caption_issues,
)
from kdp_studio.providers.base import ProviderError
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider, FakeVisionProvider
from kdp_studio.services.common import load_book_ideas, open_book
from tests.conftest import (
    banner_texts_response,
    market_copy_response,
)
from tests.test_aplus import ARG, _fake_images, _manifest, book, text
from tests.test_cli import BOOK_DIR, fake_text_provider

__all__ = ["book", "fake_text_provider", "text"]  # fixture innych modułów

BANNERS = ["aplus", ARG, "--layout", "banners", "--no-qa"]
NAMES = ["banner_cover", "banner_colored", "banner_pages"]
SENTENCE = "10 coloring pages for Kids Ages 3–5"


@pytest.fixture(autouse=True)
def banner_texts(text: FakeTextProvider) -> FakeTextProvider:
    text.routes["_AplusBannerTexts"] = banner_texts_response()
    return text


def _calls(provider: FakeTextProvider, schema: str = "_AplusBannerTexts") -> int:
    return sum(1 for c in provider.calls if c.schema.__name__ == schema)


def _aplus() -> dict[str, Any]:
    info = _manifest()["aplus"]
    assert isinstance(info, dict)
    return info


def _modules() -> dict[str, dict[str, Any]]:
    return {m["name"]: m for m in _aplus()["modules"]}


def _vision(
    monkeypatch: pytest.MonkeyPatch, reject: Callable[[int], bool] = lambda n: False
) -> FakeVisionProvider:
    count = {"n": 0}

    def respond(image_png: bytes, instructions: str) -> dict[str, Any]:
        assert "background picture" in instructions
        count["n"] += 1
        if reject(count["n"]):
            return {
                "passed": False,
                "issues": [{"criterion": "text", "detail": "napis na szyldzie"}],
            }
        return {"passed": True, "issues": []}

    vision = FakeVisionProvider(respond)
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    return vision


# --- Krok --------------------------------------------------------------------------------------


def test_banners_layout_writes_three_banners(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    info = _aplus()
    assert (info["layout"], info["status"]) == ("banners", "ok")
    # Bez książek do tabeli porównawczej są 4 moduły, a nie drugi mockup w jej miejscu.
    assert [m["name"] for m in info["modules"]] == ["logo", *NAMES]
    assert {m["editor"] for m in info["modules"][1:]} == {"Standard Image Header With Text"}
    assert not any("tabela" in w for w in info["warnings"])
    for name, module in _modules().items():
        for file in module["files"]:
            path = book / file["path"]
            with Image.open(path) as image:
                assert (name, image.size, image.mode) == (name, (1940, 1200), "RGB")
                assert image.format == "JPEG"
            assert path.stat().st_size < 2 * 1024 * 1024
    # Dwa wywołania: pokolorowana strona (z referencją) i jedno tło (bez niej).
    color, backdrop = fake.requests
    assert color.reference_image is not None and backdrop.reference_image is None
    assert "Dino" in backdrop.prompt and "No text" in backdrop.prompt
    assert info["banners"]["backdrop"]["raw"] == "aplus/raw/background.png"
    assert info["banners"]["color_page"]["page"] == _modules()["banner_colored"]["pages"][0]
    assert _calls(banner_texts) == 1 and _calls(banner_texts, "_AplusTexts") == 0


def test_texts_sentence_and_alt(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    texts = _aplus()["texts"]
    assert texts["banner_cover"] == {"headline": "Dino Fun Awaits", "subheadline": SENTENCE}
    assert texts["alt"]["banner_cover"] == f"Dino Fun Awaits. {SENTENCE}. Book cover"
    for name in NAMES:  # słowa z obrazu są w tekście alternatywnym
        alt = texts["alt"][name]
        assert len(alt) <= 99
        for line in texts[name].values():
            assert line in alt
    preview = (book / "aplus.html").read_text(encoding="utf-8")
    assert "zostaw puste" in preview and f"Dino Fun Awaits. {SENTENCE}" in preview
    assert yaml.safe_load((book / "aplus/texts.yaml").read_text("utf-8"))["alt"] == texts["alt"]


def test_rerun_keeps_the_layout_and_pays_nothing(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    files = {p: p.read_bytes() for p in (book / "aplus").rglob("*") if p.is_file()}
    cost = _manifest()["cost_usd"]
    assert main(["aplus", ARG, "--no-qa"]) == ExitCode.OK  # bez --layout: układ z manifestu
    assert _aplus()["layout"] == "banners"
    assert len(fake.requests) == 2 and _calls(banner_texts) == 1
    assert _manifest()["cost_usd"] == cost
    assert {p: p.read_bytes() for p in files} == files


def test_switching_layouts_keeps_paid_images(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--color-page"]) == ExitCode.OK
    assert _aplus()["layout"] == "classic"
    page = _aplus()["color_page"]["page"]
    assert main(BANNERS) == ExitCode.OK
    assert len(fake.requests) == 2  # tylko tło: strona była już pokolorowana
    assert _modules()["banner_colored"]["pages"] == [page]
    assert main(["aplus", ARG, "--layout", "classic", "--color-page"]) == ExitCode.OK
    assert main(BANNERS) == ExitCode.OK
    assert len(fake.requests) == 2


def test_comparison_is_the_fifth_module(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _fake_images(monkeypatch)
    params = tmp_path / "book.yaml"
    entries = [{"asin": "B0ABCDEFGH", "book": str(BOOK_DIR.resolve())}]
    other = tmp_path / "other"
    other.mkdir()
    for name in ("manifest.json", "ideas.json"):
        (other / name).write_bytes((book / name).read_bytes())
    entries.append({"asin": "B0OTHERBOO", "book": str(other)})
    data = {"aplus": {"layout": "banners", "qa": False, "comparison": entries}}
    params.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["aplus", ARG, "--config-file", str(params)]) == ExitCode.OK
    assert [m["name"] for m in _aplus()["modules"]] == ["logo", *NAMES, "comparison"]
    assert len(_aplus()["chart"]) == 2


def test_unknown_layout_is_exit_1(
    book: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["aplus", ARG, "--layout", "hero"]) == ExitCode.VALIDATION_ERROR
    assert "nieznany układ hero" in capsys.readouterr().err


def test_redo_feature_needs_columns(
    book: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([*BANNERS, "--redo-feature", "1"]) == ExitCode.VALIDATION_ERROR
    assert "układ banners nie ma kolumn" in capsys.readouterr().err


# --- Tło ---------------------------------------------------------------------------------------


def test_failed_backdrop_falls_back_to_a_plain_color(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(request: Any) -> ProviderError | None:
        if request.reference_image is None:
            return ProviderError("moderacja odrzuciła", fatal=False)
        return None

    _fake_images(monkeypatch, fail=fail)
    assert main(BANNERS) == ExitCode.OK
    info = _aplus()
    assert info["banners"]["backdrop"] is None and info["background"] is not None
    assert any("jednolity kolor" in w and "moderacja" in w for w in info["warnings"])
    assert all(_modules()[name]["files"] for name in NAMES)


def test_backdrop_qa_retries_and_keeps_the_rejected_file(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    vision = _vision(monkeypatch, lambda n: n == 1)
    assert main([*BANNERS[:-1], "--qa"]) == ExitCode.OK
    entry = _aplus()["banners"]["backdrop"]
    assert (entry["attempts"], entry["qa"]["pass"]) == (2, True)
    assert (book / "aplus/rejected/background_try1.png").is_file()
    assert not (book / "aplus/raw/background_new.png").exists()
    assert len(vision.calls) == 2 and len(fake.requests) == 3


def test_backdrop_made_without_qa_is_checked_once(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    vision = _vision(monkeypatch)
    for _ in range(2):
        assert main(["aplus", ARG, "--qa"]) == ExitCode.OK
    assert len(vision.calls) == 1 and len(fake.requests) == 2


def test_backdrop_rejected_every_time(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    vision = _vision(monkeypatch, lambda n: True)
    assert main([*BANNERS[:-1], "--qa"]) == ExitCode.OK
    assert len(vision.calls) == 3  # 1 + qa_max_retries
    assert any("napis na szyldzie" in w for w in _aplus()["warnings"])


def test_failed_coloring_drops_only_that_banner(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(request: Any) -> ProviderError | None:
        if request.reference_image is not None:
            return ProviderError("moderacja odrzuciła", fatal=False)
        return None

    _fake_images(monkeypatch, fail=fail)
    assert main(BANNERS) == ExitCode.PARTIAL
    assert "nie powstał banner_colored" in capsys.readouterr().err
    modules = _modules()
    assert "moderacja" in modules["banner_colored"]["error"]
    assert modules["banner_cover"]["files"] and modules["banner_pages"]["files"]
    assert _aplus()["status"] == "partial"
    _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--no-qa"]) == ExitCode.OK
    assert _modules()["banner_colored"]["files"] and _aplus()["status"] == "ok"


# --- Teksty --------------------------------------------------------------------------------------


def test_bad_headlines_are_asked_for_again(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    answers = [
        banner_texts_response(
            cover_headline="The Best Barbie Book", pages_headline="A headline that is far too long"
        ),
        banner_texts_response(),
    ]
    banner_texts.routes["_AplusBannerTexts"] = lambda *_: answers.pop(0)
    assert main(BANNERS) == ExitCode.OK
    prompt = [c for c in banner_texts.calls if c.schema.__name__ == "_AplusBannerTexts"][1].user
    assert "chroniona nazwa" in prompt and "„best”" in prompt and "31 znaków" in prompt


def test_protected_name_twice_is_an_error_of_that_banner(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    banner_texts.routes["_AplusBannerTexts"] = banner_texts_response(cover_headline="Barbie Fun")
    assert main(BANNERS) == ExitCode.PARTIAL
    modules = _modules()
    assert "Barbie" in modules["banner_cover"]["error"] and not modules["banner_cover"]["files"]
    assert modules["banner_pages"]["files"]


def test_hand_edited_headline_is_drawn_and_kept(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    path = book / "aplus/texts.yaml"
    before = (book / "aplus/02_banner_cover.jpg").read_bytes()
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["banner_cover"]["headline"] = "Roar and Color"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert main(["aplus", ARG, "--no-qa"]) == ExitCode.OK
    info = _aplus()
    assert info["texts_edited"] and info["texts"]["banner_cover"]["headline"] == "Roar and Color"
    assert (book / "aplus/02_banner_cover.jpg").read_bytes() != before
    assert any("bez napisów z obrazu: „Roar and Color”" in w for w in info["warnings"])
    assert _calls(banner_texts) == 1 and len(fake.requests) == 2


def test_edited_classic_texts_survive_the_new_layout(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    assert main(["aplus", ARG]) == ExitCode.OK
    path = book / "aplus/texts.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["header_fan"]["headline"] = "Mine"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    for _ in range(2):
        assert main(BANNERS) == ExitCode.OK
        texts = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert texts["header_fan"]["headline"] == "Mine"
        assert texts["banner_cover"]["headline"] == "Dino Fun Awaits"
    assert _calls(banner_texts) == 1
    assert main(["aplus", ARG, "--layout", "classic"]) == ExitCode.OK
    assert _aplus()["texts"]["header_fan"]["headline"] == "Mine"
    assert _calls(banner_texts, "_AplusTexts") == 1


def test_model_error_leaves_edited_texts_alone(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    assert main(["aplus", ARG]) == ExitCode.OK
    path = book / "aplus/texts.yaml"
    path.write_text(path.read_text("utf-8").replace("Dinosaurs to Color", "Mine"), "utf-8")
    edited = path.read_bytes()

    def fail(*_: Any) -> dict[str, Any]:
        raise ProviderError("przerwa w usłudze", fatal=False)

    banner_texts.routes["_AplusBannerTexts"] = fail
    assert main(BANNERS) == ExitCode.PARTIAL
    assert path.read_bytes() == edited
    assert all("nie ma tekstów" in _modules()[name]["error"] for name in NAMES)
    banner_texts.routes["_AplusBannerTexts"] = banner_texts_response()
    assert main(["aplus", ARG, "--no-qa"]) == ExitCode.OK
    assert _aplus()["texts"]["header_fan"]["headline"] == "Mine"


def test_captions_in_alt_texts() -> None:
    banner = BannerCopy(headline="Ready to Roar?", subheadline="Eggs and friends")
    alt = banner_alt(banner, "Three pages", 99)
    assert alt == "Ready to Roar? Eggs and friends. Three pages"
    assert banner_alt(banner, alt, 99) == alt
    assert alt_description(banner, alt) == "Three pages"
    copy = AplusCopy(banner_pages=banner, alt={"banner_pages": "Three pages"})
    assert len(caption_issues(copy)) == 1
    assert caption_issues(AplusCopy(banner_pages=banner)) == []


def test_limits_clip_headlines_but_not_the_sentence(repo_config: AppConfig) -> None:
    long = "words " * 20
    copy = AplusCopy(
        banner_cover=BannerCopy(headline=long, subheadline=long.strip()),
        banner_pages=BannerCopy(headline="Short", subheadline=long),
    )
    fitted, warnings = apply_limits(copy, repo_config.settings.aplus.limits, AplusBannerLimits())
    assert fitted.banner_cover is not None and fitted.banner_pages is not None
    assert len(fitted.banner_cover.headline) <= 30
    assert fitted.banner_cover.subheadline == long.strip()
    assert len(fitted.banner_pages.subheadline) <= 45
    assert len(warnings) == 2


# --- Rysowanie -----------------------------------------------------------------------------------


def _style(config: AppConfig, **changes: Any) -> banners.BannerStyle:
    cover = config.settings.cover
    settings = config.settings.aplus.banners.model_copy(update=changes)
    return banners.BannerStyle(cover.title_font_path, cover.title_font_variation, settings)


def _busy(size: tuple[int, int]) -> Image.Image:
    noise = np.random.default_rng(1).integers(0, 256, (size[1] // 40, size[0] // 40, 3), np.uint8)
    return Image.fromarray(noise).resize(size, Image.Resampling.NEAREST)


def _backgrounds() -> dict[str, Image.Image]:
    size = (1940, 1200)
    return {
        "white": Image.new("RGB", size, (255, 255, 255)),
        "black": Image.new("RGB", size, (0, 0, 0)),
        "grey": Image.new("RGB", size, (119, 119, 119)),
        "busy": _busy(size),
    }


@pytest.mark.parametrize("background", ["white", "black", "grey", "busy"])
def test_texts_are_inside_legible_and_contrasting(repo_config: AppConfig, background: str) -> None:
    canvas = _backgrounds()[background]
    style, fan = _style(repo_config), AplusFan()
    page = Image.new("L", (850, 1100), 255)
    page.paste(0, (200, 300, 600, 800))
    front = Image.new("RGB", (850, 1100), (200, 60, 60))
    made = [
        banners.cover_banner(canvas, front, "Cozy Trucks, Snowy Fun Time!", SENTENCE, style, fan),
        banners.cards_banner(canvas, [page, page], "From Lines to Bright Colors", "", style, fan),
        banners.cards_banner(
            canvas, [page] * 3, "Peek Inside the Book", "Trucks, snowmen and a lot more", style, fan
        ),
    ]
    for banner in made:
        assert banner.image.size == canvas.size
        assert banner.contrast is not None and banner.contrast >= 4.5
        for px in banner.letter_px.values():
            assert px >= repo_config.settings.aplus.banners.min_letter_px
        boxes = list(banner.boxes.values())
        for left, top, right, bottom in boxes:
            assert 0 <= left < right <= canvas.width and 0 <= top < bottom <= canvas.height
        for i, a in enumerate(boxes):
            for b in boxes[i + 1 :]:
                apart = a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]
                assert apart, banner.boxes
    assert all(b.patch_alpha == 0 for b in made) == (background in ("white", "black"))


def test_text_too_long_for_a_phone_is_an_error(repo_config: AppConfig) -> None:
    canvas = _backgrounds()["white"]
    front = Image.new("RGB", (850, 1100), (200, 60, 60))
    with pytest.raises(banners.BannerError, match="nie mieści się"):
        banners.cover_banner(
            canvas, front, "Very long words " * 12, SENTENCE, _style(repo_config), AplusFan()
        )


def test_crops_show_three_different_frames() -> None:
    gradient = np.zeros((1024, 1536, 3), np.uint8)
    gradient[..., 0] = np.linspace(0, 255, 1536, dtype=np.uint8)
    gradient[..., 1] = np.linspace(0, 255, 1024, dtype=np.uint8)[:, None]
    image = Image.fromarray(gradient)
    crops = [banners.crop_backdrop(image, (194, 120), 0.86, at) for at in banners.CROPS.values()]
    assert len({np.asarray(c).tobytes() for c in crops}) == 3
    assert {c.size for c in crops} == {(194, 120)}


@pytest.mark.parametrize(
    "changes", [{"background_prompt": "A {place}"}, {"accent": (0, 0, 300)}, {"text_colors": []}]
)
def test_banner_settings_are_validated(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        AplusBanners(**changes)


# --- Plan i kopia na rynek ---------------------------------------------------------------------


def _plan(capsys: pytest.CaptureFixture[str], *args: str) -> dict[str, Any]:
    capsys.readouterr()
    assert main(["aplus", ARG, *args, "--plan", "--json"]) == ExitCode.OK
    data = json.loads(capsys.readouterr().out)
    assert isinstance(data, dict)
    return data


def test_plan_shows_backdrop_and_coloring(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    plan = _plan(capsys, "--layout", "banners", "--qa")
    items = {item["name"]: item for item in plan["items"]}
    assert {"teksty A+", "tło banerów"} <= set(items) and len(items) == 3
    kinds = {c["kind"]: (c["count"], c["max_count"]) for c in items["tło banerów"]["calls"]}
    assert kinds == {"image": (1, 3), "vision": (1, 3)}
    assert items["tło banerów"]["calls"][0]["cost_usd"] > 0
    assert not (BOOK_DIR / "aplus").exists()
    _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    assert _plan(capsys, "--no-qa")["items"] == []
    (check,) = _plan(capsys, "--qa")["items"]
    kinds = {c["kind"]: (c["count"], c["max_count"]) for c in check["calls"]}
    assert kinds == {"image": (0, 3), "vision": (1, 4)}


def test_spent_limit_leaves_plain_banners_out(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_images(monkeypatch)
    spent = _manifest()["cost_usd"]
    assert main([*BANNERS, "--max-cost", str(spent + 0.0001)]) == ExitCode.BUDGET_EXCEEDED
    info = _aplus()
    assert info["status"] == "partial" and info["banners"]["backdrop"] is None


def test_market_copy_reuses_the_banner_images(
    book: Path,
    banner_texts: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(BANNERS) == ExitCode.OK
    banner_texts.routes["_LLMMarketCopy"] = market_copy_response()

    def no_images(name: str, model: str) -> FakeImageProvider:
        raise AssertionError("kopia nie może tworzyć dostawcy grafik")

    monkeypatch.setattr(cli, "create_image_provider", no_images)
    assert main(["market-copy", ARG, "--market", "DE"]) == ExitCode.OK
    call = next(c for c in banner_texts.calls if c.schema.__name__ == "_LLMMarketCopy")
    assert "banner_cover.headline: Dino Fun Awaits" in call.user
    assert "alt.banner_cover: Book cover\n" in call.user  # bez napisów: dopisze je program
    assert SENTENCE not in call.user
    copy = next(p for p in BOOK_DIR.parent.iterdir() if p.name.endswith("_de"))
    info = json.loads((copy / "manifest.json").read_text(encoding="utf-8"))["aplus"]
    assert (info["layout"], info["status"]) == ("banners", "ok")
    assert info["texts"]["banner_cover"] == {
        "headline": "Dinos für dich",
        "subheadline": "10 Malvorlagen für Kinder von 3 bis 5 Jahren",
    }
    assert info["texts"]["alt"]["banner_cover"].startswith("Dinos für dich. 10 Malvorlagen")
    for raw in ("background.png", f"{info['banners']['color_page']['page']}_color.png"):
        source = (book / "aplus/raw" / raw).read_bytes()
        assert (copy / "aplus/raw" / raw).read_bytes() == source
    # Niemiecki tytuł zmienia prompt tła, ale kopia nie płaci za nowe.
    assert main(["aplus", str(copy), "--no-qa"]) == ExitCode.OK
    assert len(fake.requests) == 2


def test_prompt_has_no_character_names(
    book: Path,
    repo_config: AppConfig,
) -> None:
    manifest = open_book(book).manifest
    manifest.input.characters = [Character(look="a small ginger kitten", name="Feliks")]
    ideas = load_book_ideas(book)
    places = ["attic", "park near Feliks", "park near Feliks"]
    ideas = ideas.model_copy(
        update={
            "book": ideas.book.model_copy(update={"title": "Feliks in Snow Coloring Book"}),
            "theme_anchors": ["snow", "feliks house"],
            "pages": [
                idea.model_copy(update={"setting": places[i % 3]})
                for i, idea in enumerate(ideas.pages)
            ],
        }
    )
    prompt = BackdropMaker(book, manifest, ideas, repo_config, "medium", False).prompt()
    assert "feliks" not in prompt.lower() and "snow" in prompt
    assert "Coloring Book" not in prompt  # na tle nie ma być książki
    assert "park near the small ginger kitten or attic" in prompt
