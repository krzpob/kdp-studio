"""FR-31: `--badge-corner` wskazuje róg plakietki, gdy wybór programu zasłania postać."""

from __future__ import annotations

from pathlib import Path
from typing import get_args

import pytest

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, BadgeCorner
from kdp_studio.pipeline.cover import BadgeRequest
from tests.conftest import CoverVision
from tests.test_age_badge import AGES, NoImages, _manifest, book  # noqa: F401
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_cover_text_colors import _cover, _run

CORNERS: tuple[BadgeCorner, ...] = get_args(BadgeCorner)


@pytest.mark.parametrize("corner", CORNERS)
def test_badge_stands_in_the_given_corner(
    tmp_path: Path, repo_config: AppConfig, corner: BadgeCorner
) -> None:
    badge = BadgeRequest(AGES, "snowflake", 3, corner=corner)

    drawn = _cover(tmp_path, repo_config, badge=badge).age_badge

    assert drawn is not None and drawn.corner == corner


def test_new_corner_redraws_the_cover_from_saved_images(
    book: CoverVision,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert _run("--subtitle-mode", "badge") == ExitCode.OK
    first = _manifest()["cover"]["age_badge"]["corner"]
    other = next(c for c in CORNERS if c != first)
    cost = _manifest()["cost_usd"]
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: NoImages())

    assert _run("--subtitle-mode", "badge", "--badge-corner", other) == ExitCode.OK

    data = _manifest()
    assert data["cover"]["age_badge"]["corner"] == other
    assert data["cover"]["text_options"]["badge_corner"] == other
    assert data["cost_usd"] == cost
    # Powrót do auto to też tylko nowe napisy.
    assert _run("--subtitle-mode", "badge") == ExitCode.OK
    assert _manifest()["cover"]["age_badge"]["corner"] == first
    assert _manifest()["cost_usd"] == cost


def test_unknown_corner_stops_before_any_api_call(
    book: CoverVision,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    capsys.readouterr()

    assert main(["cover", "output/x", "--badge-corner", "middle"]) == ExitCode.VALIDATION_ERROR
    assert _run("--badge-corner", "middle") == ExitCode.VALIDATION_ERROR
    assert "--badge-corner: nieznana wartość 'middle'" in capsys.readouterr().err
