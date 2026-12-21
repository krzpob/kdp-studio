"""FR-31: płatek śniegu jest równy w sześciu kierunkach, a napis każdego rynku mieści się w nim."""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from kdp_studio.config import BadgeLabel, load_config
from kdp_studio.pipeline import age_badge
from kdp_studio.pipeline.cover import BadgeRequest, _badge_layout

LABELS: tuple[BadgeLabel, ...] = ("ages", "kids")


@pytest.mark.parametrize("degrees", [60, 120, 180])
def test_snowflake_arms_are_alike(degrees: int) -> None:
    mask = age_badge.shape_mask("snowflake", (601, 601))
    img = Image.fromarray(mask.astype(np.uint8) * 255)
    rotated = np.asarray(img.rotate(degrees, center=(300, 300))) > 127

    assert (mask ^ rotated).sum() / mask.sum() < 0.02


def test_badge_text_of_every_market_fits_in_snowflake() -> None:
    config = load_config()
    ranges = [age.age_range for age in config.ages.values() if age.age_range]
    checked = 0
    for market, profile in config.markets.markets.items():
        if profile.terms.age_badge is None:
            continue
        cover = config.for_market(market).settings.cover
        for label in LABELS:
            for age_range in ranges:
                lines = profile.terms.age_badge.lines(label, age_range)
                layout = _badge_layout(
                    BadgeRequest(lines, "snowflake", 0), cover, 120, (1150, 1150), 300
                )
                text = np.zeros(layout.mask.shape, dtype=bool)
                cx, cy = age_badge.text_center("snowflake", layout.size)
                tall = sum(t.outline.shape[0] for t in layout.texts) + layout.gap
                y = round(layout.pad + cy - tall / 2)
                for line in layout.texts:
                    height, width = line.outline.shape
                    x = round(layout.pad + cx - width / 2)
                    text[y : y + height, x : x + width] |= line.outline
                    y += height + layout.gap

                assert not (text & ~layout.mask).any(), (market, lines)
                checked += 1
    assert checked
