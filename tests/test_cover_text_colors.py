"""Kolory napisów okładki podane przez użytkownika i biała otoczka tytułu (FR-15, FR-31).

`--title-color #RRGGBB` wygrywa z paletą, `--badge-fill`/`--badge-text` ustawiają kolory
plakietki z wiekiem, a `--title-halo` dodaje białą otoczkę wokół czarnego obrysu liter.
Zmiana samych napisów składa okładkę z zapisanych grafik, bez modelu obrazu.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import pytest

from kdp_studio import cli
from kdp_studio.book_input import CoverInput
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AgeBadgeSettings, AppConfig, CoverSettings, parse_color
from kdp_studio.pipeline.cover import BadgeRequest, CoverBuild, build_cover
from kdp_studio.pipeline.cover_geometry import CoverGeometry
from tests.conftest import CoverVision
from tests.test_age_badge import AGES, LONG, NoImages, _manifest, book  # noqa: F401
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_cover_front import _page
from tests.test_cover_thumbnail import ARG, _geometry, _no_change, _sky_and_red

PINK = (253, 94, 165)
WHITE = (255, 255, 255)


def test_colors_from_hex_channels_and_names() -> None:
    assert parse_color("#FD5EA5") == PINK
    assert parse_color("#fd5ea5") == PINK
    assert parse_color(" 253, 94,165 ") == PINK
    assert parse_color("white") == WHITE
    assert parse_color("Light-Blue") == (190, 226, 255)
    for bad in ("gold", "#FD5EA", "#GG0000", "1,2", "256,0,0", "-1,0,0", ""):
        with pytest.raises(ValueError, match="nieznany kolor"):
            parse_color(bad)


def test_book_file_colors_are_saved_as_hex() -> None:
    cover = CoverInput.model_validate(
        {"title_color": "253,94,165", "badge_fill": "white", "badge_text": "#fd5ea5"}
    )
    assert (cover.title_color, cover.badge_fill, cover.badge_text) == (
        "#FD5EA5",
        "#FFFFFF",
        "#FD5EA5",
    )
    assert CoverInput.model_validate({"title_color": "palette", "badge_fill": "auto"}).title_color
    for key, value in (("title_color", "gold"), ("badge_fill", "gold"), ("badge_text", "auto")):
        with pytest.raises(ValueError, match="nieznany kolor"):
            CoverInput.model_validate({key: value})
    with pytest.raises(ValueError):
        AgeBadgeSettings(fill="gold")


def _cover(
    tmp_path: Path,
    config: AppConfig,
    title_color: str = "palette",
    title_halo: bool | None = None,
    badge: BadgeRequest | None = None,
    settings: CoverSettings | None = None,
    geometry: CoverGeometry | None = None,
) -> CoverBuild:
    page = _page(tmp_path / "p.png")
    return build_cover(
        geometry or _geometry(),
        settings or config.settings.cover,
        page,
        [page] * 3,
        "Winter Fashion Coloring Book",
        LONG,
        colorize=_sky_and_red,
        title_color=title_color,
        print_delta=_no_change,
        subtitle_mode="badge" if badge is not None else "text",
        badge=badge,
        title_halo=title_halo,
    )


def _ink(build: CoverBuild, name: str) -> np.ndarray:
    """Kolory liter (warstwa koloru tam, gdzie nie ma K100 ani papieru) w prostokącie `name`."""
    rect = build.placements[name]
    color = np.asarray(build.layers.color.crop(rect)).reshape(-1, 3)
    black = np.asarray(build.layers.black.crop(rect)).reshape(-1)
    paper = np.asarray(build.layers.paper.crop(rect)).reshape(-1)
    return np.asarray(color[(black != 0) & (paper != 0)])


def test_title_color_given_as_a_color_beats_the_palette(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    build = _cover(tmp_path, repo_config, title_color="#FD5EA5")
    colors = build.title_colors
    assert colors is not None and colors.title == PINK and colors.source == "manual"
    assert colors.subtitle == WHITE
    pixels = _ink(build, "title")
    assert (pixels == PINK).all(axis=1).sum() > 100
    # Bez koloru z modelu (szkic) podany kolor też wygrywa z ustawieniami.
    page = _page(tmp_path / "p.png")
    sketch = build_cover(
        _geometry(),
        repo_config.settings.cover,
        page,
        [page] * 3,
        "Winter Fashion",
        "",
        title_color="#FD5EA5",
    )
    assert sketch.title_colors is not None and sketch.title_colors.title == PINK


def test_badge_colors_given_by_the_user_win_and_weak_contrast_only_warns(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    badge = BadgeRequest(AGES, "snowflake", 3, fill=WHITE, text=PINK)
    build = _cover(tmp_path, repo_config, badge=badge)
    drawn = build.age_badge
    assert drawn is not None
    assert drawn.fill == WHITE and drawn.text == PINK and drawn.fill_source == "manual"
    assert drawn.contrast < repo_config.settings.cover.title_min_contrast  # 2.9:1
    (warning,) = [w for w in build.warnings if "słaby kontrast napisu" in w]
    assert "#FD5EA5" in warning and "#FFFFFF" in warning
    rect = drawn.rect
    color = np.asarray(build.layers.color.crop(rect)).reshape(-1, 3)
    assert (color == WHITE).all(axis=1).sum() > 100 and (color == PINK).all(axis=1).sum() > 100
    # Czerwony napis na białym: kontrast wystarcza, bez ostrzeżenia.
    red = BadgeRequest(AGES, "snowflake", 3, fill=WHITE, text=(205, 32, 44))
    ok = _cover(tmp_path, repo_config, badge=red)
    assert not [w for w in ok.warnings if "słaby kontrast napisu" in w]


def test_title_halo_is_bare_paper_around_the_outline(
    tmp_path: Path, repo_config: AppConfig
) -> None:
    plain = _cover(tmp_path, repo_config)
    halo = _cover(tmp_path, repo_config, title_halo=True)
    for build in (plain, halo):
        rect = build.placements["title"]
        geometry = _geometry()
        key = geometry.px(geometry.key_front)
        assert key[0] <= rect[0] and key[1] <= rect[1] and rect[2] <= key[2] and rect[3] <= key[3]
    paper_plain = np.asarray(plain.layers.paper.crop(plain.placements["title"]))
    paper_halo = np.asarray(halo.layers.paper.crop(halo.placements["title"]))
    assert not (paper_plain == 0).any()  # tytuł bez otoczki leży na grafice
    assert (paper_halo == 0).mean() > 0.05  # otoczka: sam papier K0
    black = np.asarray(halo.layers.black.crop(halo.placements["title"]))
    assert not ((paper_halo == 0) & (black == 0)).any()  # otoczka bez konturów K100
    assert halo.title_contrast >= plain.title_contrast
    # Otoczka zabiera miejsce obrysowi, więc tytuł nie wychodzi poza title_width.
    assert halo.title_width <= repo_config.settings.cover.title_width + 0.01
    # Ustawienie title_halo działa też bez flagi.
    on = repo_config.settings.cover.model_copy(update={"title_halo": True})
    assert (np.asarray(_cover(tmp_path, repo_config, settings=on).layers.paper) == 0).any()


def _run(*flags: str) -> int:
    return main(["cover", ARG, "--no-select-pages", *flags])


def test_new_colors_redraw_the_cover_from_saved_images(
    book: CoverVision,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert _run("--subtitle-mode", "badge") == ExitCode.OK
    cost = _manifest()["cost_usd"]
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: NoImages())
    capsys.readouterr()
    flags = ["--title-color", "#fd5ea5", "--title-halo", "--badge-fill", "white"]
    assert _run("--subtitle-mode", "badge", *flags, "--badge-text", "253,94,165") == 0
    out = capsys.readouterr().out
    assert "składam ją z zapisanych grafik" in out
    assert "Kolory tytułu podane ręcznie: tytuł #FD5EA5" in out
    data = _manifest()
    assert data["cost_usd"] == cost
    cover: dict[str, Any] = data["cover"]
    assert cover["status"] == "ok"
    assert cover["title_colors"]["source"] == "manual"
    assert cover["title_colors"]["title"] == list(PINK)
    assert cover["age_badge"]["fill_rgb"] == list(WHITE)
    assert cover["age_badge"]["text_rgb"] == list(PINK)
    assert cover["age_badge"]["fill_source"] == "manual"
    options = cover["text_options"]
    assert options["title_color"] == "#FD5EA5" and options["title_halo"] is True
    assert options["badge_fill"] == "#FFFFFF" and options["badge_text"] == "#FD5EA5"


def test_bad_colors_stop_before_any_api_call(
    book: CoverVision,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()
    assert _run("--badge-fill", "gold", "--badge-text", "auto") == ExitCode.VALIDATION_ERROR
    err = capsys.readouterr().err
    assert "--badge-fill: nieznana wartość 'gold'; dozwolone: auto albo kolor" in err
    assert "--badge-text: nieznana wartość 'auto'; dozwolone: kolor" in err
    assert book.calls == []
