"""FR-31: plakietka z wiekiem na przodzie okładki zamiast nieczytelnego podtytułu.

Kształty i wybór (`pipeline/age_badge.py`), tryby podtytułu w `build_cover()`, kolor i róg
plakietki, kontrole przed API, manifest, QA i nowe napisy na zapisanych grafikach.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from PIL import Image, ImageDraw

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import BADGE_SHAPES, AppConfig, BadgeShape
from kdp_studio.pipeline.age_badge import (
    badge_lines,
    box_size,
    choose_shape,
    shape_mask,
    shape_seed,
    text_center,
)
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.cover import BadgeRequest, CoverBuild, build_cover
from kdp_studio.pipeline.cover_colors import to_lab
from kdp_studio.pipeline.cover_geometry import CoverGeometry
from kdp_studio.pipeline.cover_vision import qa_instructions
from kdp_studio.providers.base import ImageRequest, ImageResult
from kdp_studio.providers.fake import FakeVisionProvider
from kdp_studio.services.cover import badge_problems
from tests.conftest import CoverVision
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_cover_front import _page
from tests.test_cover_thumbnail import (
    ARG,
    BOOK,
    GENERATE,
    RED,
    PaletteProvider,
    _geometry,
    _no_change,
    _sky_and_red,
)

LONG = "for Kids Ages 6-8 with Santa, Snowmen, Reindeer, Elves and Big Monster Trucks"
AGES = ("AGES", "6-8")
STARBURST = BadgeRequest(AGES, "starburst", 3)


# --- Tekst i kształt ----------------------------------------------------------------------------


def test_badge_lines_come_from_the_market_with_a_plain_hyphen(repo_config: AppConfig) -> None:
    terms = repo_config.markets.markets
    assert badge_lines(terms["US"].terms.age_badge, "ages", (6, 8)) == ("AGES", "6-8")
    assert badge_lines(terms["US"].terms.age_badge, "kids", (3, 5)) == ("FOR KIDS", "3-5")
    assert badge_lines(terms["PL"].terms.age_badge, "ages", (6, 8)) == ("WIEK", "6-8 LAT")
    assert badge_lines(terms["DE"].terms.age_badge, "kids", (6, 8)) == ("FÜR KINDER", "6-8 JAHRE")
    assert badge_lines(terms["US"].terms.age_badge, "ages", None) is None  # dorośli
    assert terms["JP"].terms.age_badge is None
    assert badge_lines(None, "ages", (6, 8)) is None


def test_age_badge_terms_need_both_numbers(repo_config: AppConfig) -> None:
    from kdp_studio.config import AgeBadgeTerms

    with pytest.raises(ValueError, match="druga linia"):
        AgeBadgeTerms(kids=("FOR KIDS", "{min}+"), ages=("AGES", "{min}-{max}"))
    with pytest.raises(ValueError):
        AgeBadgeTerms(kids=("FOR {min}", "{min}-{max}"), ages=("AGES", "{min}-{max}"))


def test_shape_comes_from_the_theme_words(repo_config: AppConfig) -> None:
    badge = repo_config.settings.cover.age_badge
    assert choose_shape(badge, "auto", ["Christmas Monster Trucks"]) == "snowflake"
    assert choose_shape(badge, "auto", ["kitchen", "Monster Trucks in the Mud"]) == "splat"
    assert choose_shape(badge, "auto", ["Easter Bunnies"]) == "egg"
    assert choose_shape(badge, "auto", ["Snowy Hills"]) == "starburst"  # całe słowa
    assert choose_shape(badge, "auto", ["Dino Fun"]) == badge.default_shape
    assert choose_shape(badge, "heart", ["Christmas"]) == "heart"  # wybór wygrywa


@pytest.mark.parametrize("shape", BADGE_SHAPES)
def test_every_shape_holds_its_text(shape: BadgeShape) -> None:
    for text_w, text_h in ((120, 60), (60, 70)):
        size = box_size(shape, text_w, text_h)
        mask = shape_mask(shape, size, seed=7)
        assert mask.shape == (size[1], size[0])
        cx, cy = text_center(shape, size)
        box = mask[
            round(cy - text_h / 2) : round(cy + text_h / 2),
            round(cx - text_w / 2) : round(cx + text_w / 2),
        ]
        assert box.size and box.all(), shape
        assert mask.mean() < 0.95  # kształt, nie prostokąt


def test_splat_depends_on_the_seed() -> None:
    size = box_size("splat", 100, 60)
    one = shape_mask("splat", size, seed=shape_seed("Dino Fun"))
    assert np.array_equal(one, shape_mask("splat", size, seed=shape_seed("Dino Fun")))
    assert not np.array_equal(one, shape_mask("splat", size, seed=shape_seed("Kotki")))


def test_badge_problems_before_any_api_call(repo_config: AppConfig) -> None:
    assert badge_problems(repo_config, "US", "wczesnoszkolne", "badge") == []
    assert badge_problems(repo_config, "US", "dorosli", "auto") == []
    assert badge_problems(repo_config, "US", "wczesnoszkolne", "text") == []
    assert badge_problems(repo_config, "US", "dorosli", "none") == []
    assert badge_problems(repo_config, "JP", "wczesnoszkolne", "none") == []
    assert badge_problems(repo_config, "JP", "wczesnoszkolne", "text") == []
    (jp,) = badge_problems(repo_config, "JP", "wczesnoszkolne", "auto")
    assert "rynek JP nie ma tekstów plakietki" in jp and "terms.age_badge" in jp
    (adults,) = badge_problems(repo_config, "US", "dorosli", "badge_small_subtitle")
    assert "dla dorosłych" in adults


def test_theme_shapes_are_validated(repo_config: AppConfig) -> None:
    from kdp_studio.config import AgeBadgeSettings

    with pytest.raises(ValueError):
        AgeBadgeSettings(corners=["top_left", "top_left"])
    with pytest.raises(ValueError):
        AgeBadgeSettings.model_validate({"theme_shapes": [{"words": [], "shape": "egg"}]})


# --- Okładka -------------------------------------------------------------------------------------


def _build(
    tmp_path: Path,
    config: AppConfig,
    subtitle: str = LONG,
    mode: str = "auto",
    badge: BadgeRequest | None = STARBURST,
    colorize: Any = _sky_and_red,
    geometry: CoverGeometry | None = None,
    min_text_px: float | None = None,
    **settings: Any,
) -> CoverBuild:
    page = _page(tmp_path / "p.png")
    cover = config.settings.cover
    if min_text_px is not None:
        cover = cover.model_copy(update={"thumbnail_min_text_px": min_text_px})
    if settings:
        cover = cover.model_copy(update={"age_badge": cover.age_badge.model_copy(update=settings)})
    return build_cover(
        geometry or _geometry(),
        cover,
        page,
        [page] * 3,
        "Christmas Monster Trucks",
        subtitle,
        colorize=colorize,
        title_color="palette",
        print_delta=_no_change,
        subtitle_mode=mode,  # type: ignore[arg-type]
        badge=badge,
    )


def _inside(rect: tuple[int, int, int, int], outer: tuple[int, int, int, int]) -> bool:
    return (
        rect[0] >= outer[0] and rect[1] >= outer[1] and rect[2] <= outer[2] and rect[3] <= outer[3]
    )


def _overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def test_auto_puts_a_badge_in_place_of_an_unreadable_subtitle(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(tmp_path, repo_config)
    assert build.subtitle_mode == "badge"
    assert build.notes and "Podtytuł nieczytelny w miniaturze" in build.notes[0]
    assert "subtitle" not in build.placements and build.subtitle_thumb_px is None
    badge = build.age_badge
    assert badge is not None and badge.lines == AGES and badge.shape == "starburst"
    geometry = _geometry()
    assert _inside(badge.rect, geometry.px(geometry.key_front))
    assert not _overlap(badge.rect, build.placements["title"])
    assert badge.thumb_px >= repo_config.settings.cover.thumbnail_min_text_px
    assert not [w for w in build.warnings if "plakietka" in w]


def test_auto_keeps_a_readable_subtitle(tmp_path: Path, repo_config: AppConfig) -> None:
    # Przy subtitle_scale 0.45 nawet „for Kids” ma w miniaturze 160 px litery ~5.9 px.
    build = _build(tmp_path, repo_config, subtitle="for Kids", min_text_px=5.0)
    assert build.subtitle_mode == "text" and build.age_badge is None
    assert "subtitle" in build.placements and build.notes == []
    assert build.subtitle_thumb_px is not None and build.subtitle_thumb_px >= 5.0
    assert _build(tmp_path, repo_config, subtitle="for Kids").subtitle_mode == "badge"


def test_text_mode_keeps_even_a_long_subtitle_and_warns(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(tmp_path, repo_config, mode="text")
    assert build.subtitle_mode == "text" and build.age_badge is None
    assert "subtitle" in build.placements
    assert any("--subtitle-mode badge" in w for w in build.warnings)


def test_text_mode_hint_does_not_call_a_childrens_book_adult(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(tmp_path, repo_config, mode="text", badge=None)
    (warning,) = [w for w in build.warnings if w.startswith("podtytuł w miniaturze")]
    assert "dorosłych" not in warning and "ta książka nie ma plakietki" in warning


def test_none_mode_draws_only_the_title(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, mode="none")
    assert build.subtitle_mode == "none" and build.age_badge is None
    assert "subtitle" not in build.placements and "age_badge" not in build.placements
    assert build.subtitle_thumb_px is None and build.notes == []
    assert not [w for w in build.warnings if "podtytuł" in w]


LONG_TITLE = "Muñecas de moda y deportes de invierno"


def _title_build(tmp_path: Path, config: AppConfig, mode: str) -> CoverBuild:
    page = _page(tmp_path / "p.png")
    return build_cover(
        _geometry(),
        config.settings.cover.model_copy(update={"title_band": 0.2}),
        page,
        [page] * 3,
        LONG_TITLE,
        "",
        colorize=_sky_and_red,
        subtitle_mode=mode,  # type: ignore[arg-type]
    )


def test_none_mode_gives_a_long_title_more_room_above_the_art(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    text = _title_build(tmp_path, repo_config, "text")
    none = _title_build(tmp_path, repo_config, "none")
    assert none.title_thumb_px is not None and text.title_thumb_px is not None
    assert none.title_thumb_px > text.title_thumb_px
    title, art = none.placements["title"], none.placements["front_art"]
    assert title[3] <= art[1]  # nad grafiką, choć poniżej pasa tytułu
    assert title[3] - title[1] > text.placements["title"][3] - text.placements["title"][1]
    assert none.placements["front_art"] == text.placements["front_art"]  # szkic bez zmian


def test_badge_with_a_small_subtitle_at_the_bottom(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, subtitle="for Kids", mode="badge_small_subtitle")
    assert build.subtitle_mode == "badge_small_subtitle" and build.age_badge is not None
    geometry = _geometry()
    key = geometry.px(geometry.key_front)
    sub = build.placements["subtitle"]
    assert _inside(sub, key) and key[3] - sub[3] < (key[3] - key[1]) * 0.05  # dół przodu
    assert build.age_badge.rect[3] <= sub[1]  # plakietka nad podtytułem
    assert build.subtitle_thumb_px is not None


def test_adults_keep_the_subtitle(tmp_path: Path, repo_config: AppConfig) -> None:
    auto = _build(tmp_path, repo_config, badge=None)
    assert auto.subtitle_mode == "text" and auto.age_badge is None
    (warning,) = [w for w in auto.warnings if w.startswith("podtytuł w miniaturze")]
    assert "ta książka nie ma plakietki" in warning and "--subtitle-mode" not in warning
    build = _build(tmp_path, repo_config, mode="badge", badge=None)
    assert build.subtitle_mode == "text" and build.age_badge is None
    assert any("profil dla dorosłych" in w for w in build.warnings)


def test_badge_fill_differs_from_the_background_and_reads(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(tmp_path, repo_config, mode="badge")
    badge = build.age_badge
    assert badge is not None
    settings = repo_config.settings.cover
    assert badge.background_delta_e >= settings.title_palette.min_delta_e
    assert badge.contrast >= settings.title_min_contrast
    lab = to_lab(np.array([badge.fill, RED], np.uint8))
    assert float(np.linalg.norm(lab[0] - lab[1])) >= settings.title_palette.min_delta_e
    # Pod plakietką czerwony rysunek, więc ani paleta (niebo, czerwień), ani fill_rgb.
    assert badge.fill_source == "config" and badge.fill != settings.age_badge.fill_rgb


def test_badge_avoids_the_busy_corner(tmp_path: Path, repo_config: AppConfig) -> None:
    def busy_right(ref: Image.Image) -> Image.Image:
        image = _sky_and_red(ref)
        draw = ImageDraw.Draw(image)
        w, h = image.size
        for x in range(w // 2, w, 6):
            draw.line([(x, h // 3), (x, h)], fill=(250, 250, 250), width=2)
        return image

    build = _build(tmp_path, repo_config, mode="badge", colorize=busy_right)
    assert build.age_badge is not None and build.age_badge.corner.endswith("left")
    only = _build(tmp_path, repo_config, mode="badge", corners=["top_right"])
    assert only.age_badge is not None and only.age_badge.corner == "top_right"


def test_cover_qa_knows_the_badge() -> None:
    text = qa_instructions("Dino Fun", "", True, False, None, age_badge=AGES)
    assert 'the age badge "AGES 6-8"' in text and "badge with the age range" in text
    plain = qa_instructions("Dino Fun", "for Kids", True, False, None)
    assert "age badge" not in plain and "age range" not in plain


# --- CLI, manifest i nowe napisy bez modelu --------------------------------------------------


class NoImages:
    def generate(self, req: ImageRequest) -> ImageResult:
        raise AssertionError("nowe napisy nie wołają modelu obrazu")


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch) -> CoverVision:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    responder = CoverVision()
    vision = FakeVisionProvider(responder)
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    assert main([*GENERATE, "--pages", "6"]) == ExitCode.OK
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: PaletteProvider())
    return responder


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_cover_records_the_badge_and_the_options(book: CoverVision) -> None:
    flags = ["--subtitle-mode", "badge", "--badge-label", "kids", "--badge-shape", "heart"]
    assert main(["cover", ARG, "--no-select-pages", "--qa", *flags]) == ExitCode.OK
    cover = _manifest()["cover"]
    assert cover["subtitle_mode"] == "badge" and cover["subtitle_thumb_px"] is None
    assert cover["text_options"] == {
        "subtitle_mode": "badge",
        "badge_label": "kids",
        "badge_shape": "heart",
        "badge_corner": "auto",
        "title_color": "palette",
        "title_halo": False,
        "badge_fill": "auto",
        "badge_text": None,
        "title_style": "ribbon",
        "tagline": None,
    }
    badge = cover["age_badge"]
    assert badge["shape"] == "heart" and badge["label"] == "kids"
    assert badge["lines"][0] == "FOR KIDS" and "-" in badge["lines"][1]
    assert badge["thumb_px"] > 0 and badge["corner"] in {
        "top_right",
        "bottom_right",
        "bottom_left",
        "top_left",
    }
    qa = book.instructions[-1]
    assert f'the age badge "FOR KIDS {badge["lines"][1]}"' in qa


def test_new_text_options_reuse_the_saved_images(
    book: CoverVision, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["cover", ARG, "--no-select-pages", "--subtitle-mode", "text"]) == 0
    before = _manifest()
    cost = before["cost_usd"]
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: NoImages())
    capsys.readouterr()

    assert main(["cover", ARG, "--subtitle-mode", "badge", "--plan", "--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["cost_usd"] == 0 and "z zapisanych grafik" in " ".join(plan["notes"])

    assert main(["cover", ARG, "--subtitle-mode", "badge", "--badge-shape", "cloud"]) == 0
    assert "składam ją z zapisanych grafik" in capsys.readouterr().out
    after = _manifest()
    assert after["cost_usd"] == cost
    cover = after["cover"]
    assert cover["status"] == "ok" and cover["age_badge"]["shape"] == "cloud"
    assert cover["front_page"] == before["cover"]["front_page"]
    assert cover["thumbnails"] == before["cover"]["thumbnails"]
    assert cover["front"]["prompt"] == before["cover"]["front"]["prompt"]

    capsys.readouterr()
    assert main(["cover", ARG, "--subtitle-mode", "none"]) == 0
    assert "składam ją z zapisanych grafik" in capsys.readouterr().out
    cover = _manifest()["cover"]
    assert cover["subtitle_mode"] == "none" and cover["age_badge"] is None
    assert _manifest()["cost_usd"] == cost

    # Te same opcje napisów: nowe grafiki, jak zawsze; --new-images wymusza je też przy zmianie.
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: PaletteProvider())
    assert main(["cover", ARG, "--subtitle-mode", "text", "--new-images", "--plan"]) == 0
    assert "z zapisanych grafik" not in capsys.readouterr().out


def test_bad_options_stop_before_any_api_call(
    book: CoverVision, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    for flags, message in (
        (["--subtitle-mode", "big"], "--subtitle-mode: nieznana wartość 'big'"),
        (["--badge-shape", "moon"], "--badge-shape: nieznana wartość 'moon'"),
        (["--badge-label", "age"], "--badge-label: nieznana wartość 'age'"),
    ):
        assert main(["cover", ARG, *flags]) == ExitCode.VALIDATION_ERROR
        assert message in capsys.readouterr().err
    assert book.calls == []


def test_book_file_sets_the_subtitle_mode(book: CoverVision, tmp_path: Path) -> None:
    path = tmp_path / "ksiazka.yaml"
    path.write_text("cover:\n  subtitle_mode: badge\n  badge_shape: egg\n", encoding="utf-8")
    assert main(["cover", ARG, "--no-select-pages", "--config-file", str(path)]) == 0
    cover = _manifest()["cover"]
    assert cover["subtitle_mode"] == "badge" and cover["age_badge"]["shape"] == "egg"
