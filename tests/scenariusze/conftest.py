from __future__ import annotations

import shutil
from collections.abc import Generator, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.config import DEFAULT_CONFIG_DIR
from kdp_studio.pipeline.output import slugify
from tests.conftest import ConfigDirFactory, fake_settings, install_fake_cli, use_test_config
from tests.scenariusze.cli_driver import CliDriver
from tests.scenariusze.driver import Driver
from tests.scenariusze.fakes import FileFakes, MemoryFakes, NumberedImageProvider
from tests.scenariusze.service_driver import ServiceDriver
from tests.scenariusze.tags import ROOT
from tests.scenariusze.ui_server import running_ui

if TYPE_CHECKING:
    # Streamlit i Selenium mają tylko zadania ze scenariuszami @ui, więc moduł `ui_driver`
    # importują dopiero fixture'y sterownika UI.
    from selenium.webdriver.chrome.webdriver import WebDriver

    from tests.scenariusze.ui_driver import UiDriver

ARTIFACTS = ROOT / "ui-artifacts"  # log UI i zrzut strony po nieudanym scenariuszu @ui
_FAILED = pytest.StashKey[bool]()


def _settings(**overrides: Any) -> dict[str, Any]:
    """Ustawienia scenariuszy. Są dokumentacją, więc strony wstępne (FR-23) i profil CMYK
    okładki są takie jak w programie (`fake_settings()` je wyłącza): liczby stron zgadzają się
    z prawdziwą książką.
    """
    repo = yaml.safe_load((DEFAULT_CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8"))
    settings = fake_settings(front_matter=repo["front_matter"], **overrides)
    # Okładka (FR-15) z profilem CMYK dołączonym do repozytorium, jak w programie.
    settings["cover"]["cmyk"]["profile"] = repo["cover"]["cmyk"]["profile"]
    return settings


@pytest.fixture
def fakes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_dir: ConfigDirFactory
) -> MemoryFakes:
    """Fałszywi dostawcy i katalog konfiguracji jak w tests/test_cli.py."""
    text = install_fake_cli(monkeypatch, tmp_path, config_dir, _settings())
    images = NumberedImageProvider()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: images)
    return MemoryFakes(text, images)


@pytest.fixture
def cli_driver(capsys: pytest.CaptureFixture[str], fakes: MemoryFakes) -> CliDriver:
    return CliDriver(capsys, fakes)


@pytest.fixture
def uslugi_driver(capsys: pytest.CaptureFixture[str], fakes: MemoryFakes) -> ServiceDriver:
    return ServiceDriver(capsys, fakes)


# --- Sterownik UI ----------------------------------------------------------------------------


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(
    item: pytest.Item, call: pytest.CallInfo[None]
) -> Generator[None, pytest.TestReport, pytest.TestReport]:
    report = yield
    if report.failed:
        item.stash[_FAILED] = True  # dla sprzątania w `ui_driver`
    return report


@pytest.fixture
def file_fakes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, config_dir: ConfigDirFactory
) -> FileFakes:
    """Dostawcy `fake` z pliku dla wszystkich procesów; w teście nic nie jest podmienione."""
    fakes = FileFakes(tmp_path / "fake")
    kinds = ("text", "image", "vision")
    settings = _settings(
        providers={**dict.fromkeys(kinds, "fake"), "fake_responses": str(fakes.path)},
        models={kind: f"fake-{kind}" for kind in kinds},
    )
    use_test_config(monkeypatch, tmp_path, config_dir, settings)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return fakes


@pytest.fixture(scope="session")
def browser() -> Iterator[WebDriver]:
    from tests.scenariusze.ui_driver import chrome

    with chrome() as driver:
        yield driver


@pytest.fixture
def ui_driver(
    request: pytest.FixtureRequest,
    capsys: pytest.CaptureFixture[str],
    file_fakes: FileFakes,
    browser: WebDriver,
) -> Iterator[UiDriver]:
    """Osobne UI dla każdego scenariusza. Po nieudanym, także gdy UI nie ruszy, w katalogu
    `ui-artifacts/` zostaje jego log, a gdy ruszyło, także zrzut strony."""
    from tests.scenariusze.ui_driver import UiDriver

    artifacts = ARTIFACTS / slugify(request.node.name)
    shutil.rmtree(artifacts, ignore_errors=True)
    artifacts.mkdir(parents=True)
    with running_ui(artifacts / "ui.log") as url:
        yield UiDriver(capsys, file_fakes, browser, url)
        failed = request.node.stash.get(_FAILED, False)
        if failed:
            browser.save_screenshot(str(artifacts / "strona.png"))
    if not failed:
        shutil.rmtree(artifacts)


@pytest.fixture
def driver(driver_name: str, request: pytest.FixtureRequest) -> Driver:
    """Sterownik z tagu scenariusza; `driver_name` parametryzuje wtyczka `tags`."""
    result: Driver = request.getfixturevalue(f"{driver_name}_driver")
    return result
