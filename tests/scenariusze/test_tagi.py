"""NFR-14: reguły plików .feature i wybór sterownika z tagów."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.scenariusze.cli_driver import CliDriver
from tests.scenariusze.tags import FEATURES_DIR, INTERFACES, ROOT, requirement_ids

FEATURES = sorted(FEATURES_DIR.rglob("*.feature"))

SCENARIO = """\
# language: pl
{tags}
Funkcja: Próba
  Scenariusz: Próba sterownika
    Zakładając, że działa sterownik
"""
STEPS = """\
import pytest
from pytest_bdd import given, scenarios

scenarios("proba.feature")

@pytest.fixture
def driver(driver_name):
    return driver_name

@given("działa sterownik")
def works(driver):
    {body}
"""


def _run(
    pytester: pytest.Pytester, tags: str, *args: str, body: str = "assert driver"
) -> pytest.RunResult:
    pytester.syspathinsert(ROOT)
    files = {"proba.feature": SCENARIO.format(tags=tags), "test_proba.py": STEPS.format(body=body)}
    for name, text in files.items():
        (pytester.path / name).write_text(text, encoding="utf-8")
    return pytester.runpytest("-p", "tests.scenariusze.tags", "-v", *args)


@pytest.mark.parametrize("path", FEATURES, ids=lambda p: p.name)
def test_feature_is_polish_and_tagged(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "# language: pl"
    # Tagi funkcji, w wierszu nad „Funkcja:”, dotyczą wszystkich jej scenariuszy.
    tags = {tag.removeprefix("@") for tag in lines[1].split()}
    assert tags & set(INTERFACES), "brak tagu interfejsu, np. @cli"
    assert tags & requirement_ids(), "brak tagu wymagania, np. @FR-17"


def test_scenario_with_both_tags_still_runs_on_cli_by_default(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "@FR-17 @cli @ui", "-m", "not ui")
    result.assert_outcomes(passed=1, deselected=1)
    result.stdout.fnmatch_lines(["*[[]cli[]] PASSED*"])


def test_service_driver_runs_by_default_next_to_cli(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "@FR-17 @cli @uslugi @ui", "-m", "not ui")
    result.assert_outcomes(passed=2, deselected=1)
    result.stdout.fnmatch_lines(["*[[]cli[]] PASSED*", "*[[]uslugi[]] PASSED*"])


def test_ui_mark_selects_only_the_ui_driver(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "@FR-17 @cli @ui", "-m", "ui")
    result.assert_outcomes(passed=1, deselected=1)
    result.stdout.fnmatch_lines(["*[[]ui[]] PASSED*"])


def test_requirement_tag_selects_scenarios(pytester: pytest.Pytester) -> None:
    _run(pytester, "@FR-17 @cli", "-m", "FR-17").assert_outcomes(passed=1)


def test_unknown_tag_is_an_error(pytester: pytest.Pytester) -> None:
    result = _run(pytester, "@FR-99 @cli")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*nieznany tag @FR-99*"])


@pytest.mark.parametrize(
    ("body", "outcome"),
    [
        ("assert not driver", {"xfailed": 1}),
        ("assert driver", {"failed": 1}),  # wdrożone, a tag został
        ("raise RuntimeError", {"failed": 1}),  # błąd programu albo przygotowania
    ],
)
def test_planned_scenario(pytester: pytest.Pytester, body: str, outcome: dict[str, int]) -> None:
    _run(pytester, "@planowane @FR-21 @cli", body=body).assert_outcomes(**outcome)


def test_numbered_images_stay_different_after_postprocessing(cli_driver: CliDriver) -> None:
    assert cli_driver.new_book("Dinozaury", 24).code == 0
    book = cli_driver.book_state()
    assert book is not None
    assert len({page.final for page in book.pages.values()}) == 24
