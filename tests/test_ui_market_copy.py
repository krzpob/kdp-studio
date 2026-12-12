"""FR-29 w `AppTest`: „Kopia na inny rynek” na stronie książki. Krok działa na katalogu kopii
w fałszywym procesie (`records`), który zapisuje żądanie. Wymaga dodatku `ui`."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from tests.fake_step import records, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, market_copy, redo, step_panel, wizard
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

COPY_DIR = BOOK_DIR.with_name(f"{BOOK_DIR.name}_de")
PLAN, CONFIRM = market_copy.COPY.key("plan"), market_copy.COPY.key("confirm")
RESULT = {
    "book": str(COPY_DIR),
    "market": "DE",
    "title": "Dinos zum Ausmalen",
    "cost_usd": 0.02,
    "cover": False,
    "aplus": False,
    "problems": [],
}


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", "12"]) == ExitCode.OK
    return BOOK_DIR.resolve()


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[StepRunner]]:
    """Lista na fałszywy proces kroku, który ustawia `_install()`."""
    runners: list[StepRunner] = []
    for module in (step_panel, book_page, redo, wizard, market_copy):
        monkeypatch.setattr(module, "step_runner", lambda: runners[-1])
    yield runners
    for item in runners:
        for run in list(item._runs.values()):
            run.wait(30)


def _install(runners: list[StepRunner], path: Path, *events: dict[str, Any]) -> None:
    runners.append(StepRunner(records(path, *events)))


def _open(monkeypatch: pytest.MonkeyPatch, name: str = BOOK_DIR.name) -> AppTest:
    app = go_to(start_ui(monkeypatch), BOOK_URL)
    app.query_params["book"] = name
    app.run()
    assert not app.exception
    return app


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _confirmed(app: AppTest) -> AppTest:
    app = _click(app, market_copy.OPEN_KEY)
    app.selectbox(key=market_copy.MARKET_KEY).select("DE").run()
    return _click(_click(app, PLAN), CONFIRM)


def _wait(runners: list[StepRunner]) -> None:
    run = runners[-1].run_of(COPY_DIR.resolve())
    assert run is not None
    until(lambda: not run.running)


def test_only_markets_with_another_language(
    book: Path, monkeypatch: pytest.MonkeyPatch, runner: list[StepRunner], tmp_path: Path
) -> None:
    _install(runner, tmp_path / "job.json")
    app = _click(_open(monkeypatch), market_copy.OPEN_KEY)
    options = [o.split(" ")[0] for o in app.selectbox(key=market_copy.MARKET_KEY).options]
    assert "DE" in options and "PL" in options
    assert not {"US", "UK", "CA", "AU", "JP"} & set(options)
    assert app.button(key=PLAN).disabled  # bez rynku nie ma planu
    app = _click(app, market_copy.OPEN_KEY)  # drugi klik zamyka ramkę
    assert PLAN not in {str(b.key) for b in app.button}


def test_plan_then_copy_then_its_page(
    book: Path, monkeypatch: pytest.MonkeyPatch, runner: list[StepRunner], tmp_path: Path
) -> None:
    job = tmp_path / "job.json"
    _install(runner, job, {"event": "result", "data": RESULT})
    app = _click(_open(monkeypatch), market_copy.OPEN_KEY)
    app.selectbox(key=market_copy.MARKET_KEY).select("DE").run()
    app = _click(app, PLAN)
    assert "Bez wywołań API, z grafik oryginału" in texts(app)
    assert not job.exists() and not COPY_DIR.exists()  # plan nic nie zapisuje
    app = _click(app, CONFIRM)
    _wait(runner)
    sent = json.loads(job.read_text(encoding="utf-8"))
    assert sent["step"] == "market-copy"
    assert sent["request"]["market"] == "DE" and sent["request"]["book"] == str(book)
    # Prawdziwa kopia w miejscu tej, którą udaje proces kroku.
    assert main(["market-copy", str(BOOK_DIR), "--market", "DE"]) == ExitCode.OK
    app.run()
    assert not app.exception
    assert app.query_params["book"] in (COPY_DIR.name, [COPY_DIR.name])
    assert app.title[0].value == "Dinos zum Ausmalen"
    assert "„Dinos zum Ausmalen”, rynek DE. Gotowe: strony." in texts(app)
    assert f"Kopia książki {BOOK_DIR.name} z rynku US" in texts(app)


def test_failed_copy_shows_the_error_and_returns(
    book: Path, monkeypatch: pytest.MonkeyPatch, runner: list[StepRunner], tmp_path: Path
) -> None:
    error = {"event": "error", "type": "ProviderFailedError", "errors": ["zły klucz"]}
    _install(runner, tmp_path / "job.json", error)
    app = _confirmed(_open(monkeypatch))
    _wait(runner)
    app.run()
    assert "zły klucz" in texts(app) and "błąd dostawcy" in texts(app)
    assert f"Oryginał: {BOOK_DIR.name}" in texts(app)
    app = _click(app, step_panel.CLOSE_KEY)
    assert "zły klucz" not in texts(app)
    assert market_copy.OPEN_KEY in {str(b.key) for b in app.button}


def test_unfinished_book_has_no_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["ideas", *BASE[1:], "--pages", "12"]) == ExitCode.OK
    assert _open(monkeypatch).button(key=market_copy.OPEN_KEY).disabled
