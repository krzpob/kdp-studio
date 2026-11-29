from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.config import DEFAULT_CONFIG_DIR
from tests.conftest import ConfigDirFactory, fake_settings, install_fake_cli
from tests.scenariusze.cli_driver import CliDriver, NumberedImageProvider
from tests.scenariusze.driver import Driver


@pytest.fixture
def cli_driver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_dir: ConfigDirFactory,
    capsys: pytest.CaptureFixture[str],
) -> CliDriver:
    """CLI z fałszywymi dostawcami jak w tests/test_cli.py.

    Scenariusze są dokumentacją, więc strony wstępne (FR-23) są takie jak w programie
    (`fake_settings()` je wyłącza): liczby stron w scenariuszu zgadzają się z prawdziwą książką.
    """
    repo = yaml.safe_load((DEFAULT_CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8"))
    settings = fake_settings(front_matter=repo["front_matter"])
    text = install_fake_cli(monkeypatch, tmp_path, config_dir, settings)
    images = NumberedImageProvider()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: images)
    return CliDriver(capsys, text, images)


@pytest.fixture
def driver(driver_name: str, request: pytest.FixtureRequest) -> Driver:
    """Sterownik z tagu scenariusza; `driver_name` parametryzuje wtyczka `tags`."""
    if driver_name == "ui":
        pytest.fail("sterownik Selenium powstanie w #100, scenariusz nie może mieć jeszcze @ui")
    result: Driver = request.getfixturevalue("cli_driver")
    return result
