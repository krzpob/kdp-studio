from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.config import DEFAULT_CONFIG_DIR
from kdp_studio.providers.fake import FakeTextProvider
from tests.conftest import ConfigDirFactory, fake_settings, install_fake_cli
from tests.scenariusze.cli_driver import CliDriver, NumberedImageProvider
from tests.scenariusze.driver import Driver
from tests.scenariusze.service_driver import ServiceDriver


@pytest.fixture
def fakes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_dir: ConfigDirFactory
) -> tuple[FakeTextProvider, NumberedImageProvider]:
    """Fałszywi dostawcy i katalog konfiguracji jak w tests/test_cli.py.

    Scenariusze są dokumentacją, więc strony wstępne (FR-23) są takie jak w programie
    (`fake_settings()` je wyłącza): liczby stron w scenariuszu zgadzają się z prawdziwą książką.
    """
    repo = yaml.safe_load((DEFAULT_CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8"))
    settings = fake_settings(front_matter=repo["front_matter"])
    text = install_fake_cli(monkeypatch, tmp_path, config_dir, settings)
    images = NumberedImageProvider()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: images)
    return text, images


@pytest.fixture
def cli_driver(
    capsys: pytest.CaptureFixture[str], fakes: tuple[FakeTextProvider, NumberedImageProvider]
) -> CliDriver:
    return CliDriver(capsys, *fakes)


@pytest.fixture
def uslugi_driver(
    capsys: pytest.CaptureFixture[str], fakes: tuple[FakeTextProvider, NumberedImageProvider]
) -> ServiceDriver:
    return ServiceDriver(capsys, *fakes)


@pytest.fixture
def driver(driver_name: str, request: pytest.FixtureRequest) -> Driver:
    """Sterownik z tagu scenariusza; `driver_name` parametryzuje wtyczka `tags`."""
    if driver_name == "ui":
        pytest.fail("sterownik Selenium powstanie w #100, scenariusz nie może mieć jeszcze @ui")
    result: Driver = request.getfixturevalue(f"{driver_name}_driver")
    return result
