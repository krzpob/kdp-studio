"""FR-15 (#159): fraza rodzaju książki wyróżniona w tytule na przodzie okładki."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig
from kdp_studio.pipeline.cover import BadgeRequest, CoverBuild, build_cover
from kdp_studio.pipeline.cover_title import TitleParts, arch, parts_problems, split_title
from tests.conftest import CoverVision
from tests.test_age_badge import NoImages, _manifest, book  # noqa: F401
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_cover_front import _page
from tests.test_cover_thumbnail import ARG, _geometry, _no_change, _sky_and_red

PHRASES = ["Coloring Book"]
END = "Christmas Trucks Coloring Book"
MIDDLE = "Christmas Trucks Coloring Book for Toddlers"


@pytest.mark.parametrize(
    ("title", "parts"),
    [
        (END, TitleParts("Christmas Trucks", "Coloring Book", "")),
        (MIDDLE, TitleParts("Christmas Trucks", "Coloring Book", "for Toddlers")),
        ("Trucks: COLORING  BOOK - Big", TitleParts("Trucks", "COLORING  BOOK", "Big")),
        ("Coloring Book of Trucks", TitleParts("", "Coloring Book", "of Trucks")),
    ],
)
def test_title_splits_in_reading_order(title: str, parts: TitleParts) -> None:
    assert split_title(title, PHRASES) == parts
    assert parts_problems(title, parts) == []


@pytest.mark.parametrize("title", ["Christmas Trucks", "Coloring Book", "Coloring Books Fun"])
def test_title_without_the_phrase_is_not_split(title: str) -> None:
    assert split_title(title, PHRASES) is None


def test_reordered_parts_are_refused() -> None:
    assert parts_problems(END, TitleParts("Coloring Book", "Christmas Trucks", ""))


def test_arch_raises_the_middle() -> None:
    bent = arch(np.ones((2, 5), dtype=bool), 4)
    assert bent.shape == (6, 5)
    assert bent[0, 2] and not bent[0, 0] and bent[5, 0]


def _build(
    tmp_path: Path,
    config: AppConfig,
    title: str,
    style: str,
    *,
    subtitle: str = "Fun for Kids",
    mode: str = "badge",
    tagline: str | None = None,
) -> CoverBuild:
    settings = config.settings.cover
    page = _page(tmp_path / "page.png")
    return build_cover(
        _geometry(),
        settings,
        page,
        [page] * 3,
        title,
        subtitle,
        colorize=_sky_and_red,
        title_color="palette",
        print_delta=_no_change,
        subtitle_mode=mode,  # type: ignore[arg-type]
        badge=BadgeRequest(("AGES", "6-8"), "starburst"),
        title_style=style,  # type: ignore[arg-type]
        phrases=tuple(PHRASES),
        tagline=tagline,
    )


@pytest.mark.parametrize("style", ["ribbon", "band"])
def test_phrase_at_the_end_goes_to_the_bottom(
    tmp_path: Path, repo_config: AppConfig, style: str
) -> None:
    build = _build(tmp_path, repo_config, END, style)

    assert build.title_layout is not None and build.title_layout.position == "bottom"
    rects = build.placements
    key = _geometry().px(_geometry().key_front)
    assert rects["title_phrase"][3] == key[3]
    assert rects["title_phrase"][2] - rects["title_phrase"][0] >= 0.95 * (key[2] - key[0])
    assert rects["title"][3] < rects["title_phrase"][1]
    assert rects["age_badge"][3] < rects["title_phrase"][1]


def test_phrase_stays_above_a_drawn_subtitle(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, END, "ribbon", mode="text")

    assert build.title_layout is not None and build.title_layout.position == "band"
    assert build.placements["title_phrase"][3] <= build.placements["subtitle"][1]


def test_phrase_in_the_middle_keeps_the_order(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, MIDDLE, "ribbon")

    assert build.title_layout is not None and build.title_layout.position == "band"
    phrase = build.placements["title_phrase"]
    title = build.placements["title"]
    assert title[1] < phrase[1] and phrase[3] < title[3]  # temat nad, reszta pod


def test_color_style_keeps_the_phrase_as_a_line(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, END, "color")

    assert build.title_layout is not None and build.title_layout.position == "band"
    assert build.colorized and build.title_colors is not None
    assert build.title_layout.fill != build.title_colors.title


def test_bottom_stack_with_tagline_and_small_subtitle(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(
        tmp_path,
        repo_config,
        END,
        "ribbon",
        mode="badge_small_subtitle",
        tagline="An ABC Adventure",
    )

    rects = build.placements
    assert rects["title_phrase"][3] <= rects["subtitle"][1]
    assert rects["subtitle"][3] <= rects["tagline"][1]
    assert any("spoza tytułu" in w for w in build.warnings)


def test_title_without_the_phrase_warns_and_draws_as_before(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _build(tmp_path, repo_config, "Christmas Trucks", "ribbon")

    assert build.title_layout is None and "title_phrase" not in build.placements
    assert any("nie zawiera frazy" in w for w in build.warnings)


def test_new_style_reuses_the_saved_images(
    book: CoverVision,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert main(["cover", ARG, "--no-select-pages"]) == ExitCode.OK
    assert _manifest()["cover"]["text_options"]["title_style"] == "ribbon"
    monkeypatch.setattr("kdp_studio.cli.create_image_provider", lambda *a, **k: NoImages())

    flags = ["--title-style", "color", "--tagline", "An ABC Adventure"]
    assert main(["cover", ARG, "--no-select-pages", *flags]) == ExitCode.OK

    cover = _manifest()["cover"]
    assert cover["text_options"]["title_style"] == "color"
    assert cover["tagline"] == "An ABC Adventure"


@pytest.mark.parametrize(
    "flags", [["--title-style", "flag"], ["--tagline", "x" * 41], ["--tagline", "LEGO fun"]]
)
def test_bad_title_options_stop_before_any_api_call(
    book: CoverVision,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    flags: list[str],
) -> None:
    monkeypatch.setattr("kdp_studio.cli.create_image_provider", lambda *a, **k: NoImages())
    assert main(["cover", ARG, "--no-select-pages", *flags]) == ExitCode.VALIDATION_ERROR
