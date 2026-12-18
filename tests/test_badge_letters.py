"""Napis plakietki z wiekiem (FR-31): krój Medium i odstęp między literami.

Obrys liter wchodzi też do ich środka, więc w grubym kroju szczeliny E i S zalewają się
czernią, a przy ciasnym kroju obrysy sąsiednich liter zlewają się w jedną kreskę."""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from kdp_studio.config import AppConfig
from kdp_studio.pipeline.cover import _outlined, _text_mask, badge_font_variation
from kdp_studio.pipeline.fonts import load_font
from kdp_studio.services.cover import badge_problems
from tests.test_age_badge import AGES, _build


def _parts(mask: np.ndarray) -> int:
    count, _ = cv2.connectedComponents(mask.astype(np.uint8))
    return int(count) - 1  # bez tła


def test_spacing_moves_letters_apart_and_keeps_the_height(repo_config: AppConfig) -> None:
    cover = repo_config.settings.cover
    font = load_font(cover.title_font_path, 150, "Bold")
    plain = _text_mask("AGES", font)
    assert _text_mask("AGES", font, 0).tobytes() == plain.tobytes()
    spaced = _text_mask("AGES", font, 30)
    assert spaced.height == plain.height
    assert spaced.width - plain.width in range(85, 95)  # 3 przerwy × 30 px, ± kerning
    assert _text_mask("A", font, 30).tobytes() == _text_mask("A", font).tobytes()


def test_letter_outlines_never_touch_with_the_default_spacing(repo_config: AppConfig) -> None:
    cover = repo_config.settings.cover
    radius = 6
    bold = load_font(cover.title_font_path, 150, "Bold")
    assert _parts(_outlined("AGES", bold, radius).outline) < 4  # obrysy liter zlane
    medium = load_font(cover.title_font_path, 150, badge_font_variation(cover))
    spacing = 2 * radius + round(cover.age_badge.letter_spacing * 150)
    letters = _outlined("AGES", medium, radius, spacing=spacing)
    assert _parts(letters.outline) == 4
    # „9-12”: cztery znaki, każdy z własnym obrysem.
    assert _parts(_outlined("9-12", medium, radius, spacing=spacing).outline) == 4


def test_badge_uses_its_own_weight(repo_config: AppConfig) -> None:
    cover = repo_config.settings.cover
    assert cover.age_badge.font_variation == "Medium"
    assert badge_font_variation(cover) == "Medium"
    same = cover.model_copy(
        update={"age_badge": cover.age_badge.model_copy(update={"font_variation": None})}
    )
    assert badge_font_variation(same) == cover.title_font_variation


def test_badge_with_spacing_still_fits_and_reads(tmp_path: Path, repo_config: AppConfig) -> None:
    build = _build(tmp_path, repo_config, mode="badge")
    badge = build.age_badge
    assert badge is not None and badge.lines == AGES
    assert badge.thumb_px >= repo_config.settings.cover.thumbnail_min_text_px
    wide = _build(tmp_path, repo_config, mode="badge", letter_spacing=0.3)
    assert wide.age_badge is not None
    assert wide.age_badge.thumb_px >= repo_config.settings.cover.thumbnail_min_text_px


def test_unknown_weight_stops_before_any_api_call(repo_config: AppConfig) -> None:
    cover = repo_config.settings.cover
    broken = repo_config.model_copy(
        update={
            "settings": repo_config.settings.model_copy(
                update={
                    "cover": cover.model_copy(
                        update={
                            "age_badge": cover.age_badge.model_copy(
                                update={"font_variation": "Black"}
                            )
                        }
                    )
                }
            )
        }
    )
    (problem,) = badge_problems(broken, "US", "przedszkole", "badge")
    assert "nie ma wariantu Black" in problem and "cover.age_badge.font_variation" in problem
    assert badge_problems(broken, "US", "przedszkole", "text") == []
    assert badge_problems(repo_config, "US", "przedszkole", "badge") == []
