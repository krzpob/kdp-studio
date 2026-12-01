"""FR-25, UI-3: składanie i cena na stronie książki w `AppTest`. Wymaga dodatku `ui`."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import BookLock
from kdp_studio.services.state import book_state
from tests.fake_step import replies, slow_step, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, price_tab, step_panel
from kdp_studio.ui.step_runner import StepRun, StepRunner
from tests.ui_app import BOOK_URL, go_to, new_session, start_ui, texts

PAGES = 24
NAME = BOOK_DIR.name
FINALIZE, PRICE = book_page.FINALIZE_TAB, book_page.PRICE_TAB
Open = Callable[..., AppTest]
UseCommand = Callable[[Sequence[str]], StepRunner]


@pytest.fixture
def book() -> Path:
    """Ścieżka jak w `UiArgs`: po niej `StepRunner` rozpoznaje książkę."""
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


def _show(app: AppTest, tab: str) -> AppTest:
    go_to(app, BOOK_URL)
    app.query_params["book"] = NAME
    app.session_state[book_page.TABS_KEY] = tab
    app.run()
    assert not app.exception
    return app


@pytest.fixture
def open_tab(monkeypatch: pytest.MonkeyPatch) -> Open:
    """Nowe uruchomienie UI z otwartą kartą książki."""
    return lambda tab: _show(start_ui(monkeypatch), tab)


@pytest.fixture
def use_command(monkeypatch: pytest.MonkeyPatch) -> Iterator[UseCommand]:
    """Podmienia proces kroku; po teście kończy przebieg, który jeszcze trwa."""
    runners: list[StepRunner] = []

    def use(command: Sequence[str]) -> StepRunner:
        runner = StepRunner(command)
        runners.append(runner)
        for module in (step_panel, book_page):
            monkeypatch.setattr(module, "step_runner", lambda: runner)
        return runner

    yield use
    for runner in runners:
        run = runner.run_of(BOOK_DIR.resolve())
        if run is not None:
            run.stop()
            run.wait(30)


def _finalize(app: AppTest) -> AppTest:
    app.button(key=step_panel.FINALIZE_KEY).click().run()
    assert not app.exception
    return app


def _run_of(runner: StepRunner, book: Path) -> StepRun:
    run = runner.run_of(book)
    assert run is not None
    return run


def _ended(app: AppTest, run: StepRun) -> AppTest:
    """Strona po końcu kroku, jak po odświeżeniu przez panel."""
    run.wait(60)
    app.run()
    assert not app.exception
    return app


# --- Składanie -------------------------------------------------------------------------------


def test_finalize_changes_printing_and_shows_the_result(book: Path, open_tab: Open) -> None:
    """Prawdziwy proces, od kliknięcia do nowego stanu książki na stronie."""
    app = open_tab(FINALIZE)
    sided = app.radio(key=step_panel.SIDED_KEY)
    assert sided.value is True and sided.options == ["jednostronny", "dwustronny"]

    sided.set_value(False)
    app = _finalize(app)
    app = _ended(app, _run_of(step_panel.step_runner(), book))

    text = texts(app)
    assert "Składanie książki" in text and "gotowe]" in text
    assert "24 gotowe strony. interior.pdf: 26 stron, druk dwustronny." in text
    assert "Tryb druku: dwustronny" in app.code[0].value
    assert not book_state(book).manifest.input.single_sided
    assert {m.label: m.value for m in app.metric}["Strony książki"] == "26"
    assert app.radio(key=step_panel.SIDED_KEY).value is False
    assert not app.button(key=step_panel.FINALIZE_KEY).disabled

    app.button(key=step_panel.CLOSE_KEY).click().run()
    assert "Składanie książki" not in texts(app)


def test_choice_follows_the_book_not_the_old_session(book: Path, open_tab: Open) -> None:
    app = open_tab(FINALIZE)
    assert main(["finalize", str(BOOK_DIR), "--double-sided"]) == ExitCode.OK
    assert app.run().radio(key=step_panel.SIDED_KEY).value is False

    app.radio(key=step_panel.SIDED_KEY).set_value(True).run()
    assert app.radio(key=step_panel.SIDED_KEY).value is True  # wybór użytkownika zostaje
    _show(app, PRICE)  # zamknięta karta gubi wybór, więc wraca tryb z manifestu
    assert _show(app, FINALIZE).radio(key=step_panel.SIDED_KEY).value is False


def test_running_step_survives_a_refresh_and_stops(
    book: Path, open_tab: Open, use_command: UseCommand
) -> None:
    runner = use_command(slow_step())
    app = _finalize(open_tab(FINALIZE))
    run = _run_of(runner, book)
    until(lambda: run.messages != [])

    app = _show(new_session(), FINALIZE)  # odświeżenie strony to nowa sesja
    text = texts(app)
    assert "trwa]" in text and "czekam" in text
    assert "inne uruchomienie" not in text  # to krok z tego UI
    assert app.button(key=step_panel.FINALIZE_KEY).disabled
    assert app.radio(key=step_panel.SIDED_KEY).disabled

    app.button(key=step_panel.STOP_KEY).click().run()
    app = _ended(app, run)
    assert "zatrzymane]" in texts(app)
    assert not app.button(key=step_panel.FINALIZE_KEY).disabled


def test_book_locked_by_another_run(book: Path, open_tab: Open) -> None:
    with BookLock(book):
        app = open_tab(FINALIZE)
        assert app.button(key=step_panel.FINALIZE_KEY).disabled
        assert "inne uruchomienie" in texts(app) and ".kdp-studio.lock" in texts(app)
    assert not app.run().button(key=step_panel.FINALIZE_KEY).disabled


RESULT = {"status": "partial", "pages_ok": 23, "missing": ["page_03"], "failed_front": []}


@pytest.mark.parametrize(
    ("events", "exit_code", "expected"),
    [
        (
            [
                {"event": "message", "level": "warning", "text": "brakuje page_03"},
                {"event": "result", "data": {**RESULT, "interior": None}},
            ],
            0,
            ["częściowo]", "- brakuje page_03", "bez nowego interior.pdf"],
        ),
        (
            [{"event": "error", "type": "DataError", "errors": ["brak *ideas.json*", "drugi"]}],
            0,
            ["błąd danych]", "brak *ideas.json*", "drugi"],
        ),
        ([{"event": "error", "type": "BookBusyError", "errors": ["x"]}], 0, ["książka zajęta]"]),
        (
            [{"event": "error", "type": "BudgetExceededError", "errors": ["x"]}],
            0,
            ["przekroczony limit kosztu]"],
        ),
        (
            [{"event": "error", "type": "ProviderFailedError", "errors": ["x"]}],
            0,
            ["błąd dostawcy]"],
        ),
        ([], 3, ["awaria]", "bez wyniku (kod 3)"]),
    ],
)
def test_outcomes_in_words(
    events: list[dict[str, Any]],
    exit_code: int,
    expected: list[str],
    book: Path,
    open_tab: Open,
    use_command: UseCommand,
) -> None:
    runner = use_command(replies(*events, exit_code=exit_code))
    app = _finalize(open_tab(FINALIZE))
    app = _ended(app, _run_of(runner, book))
    text = texts(app)
    assert [part for part in expected if part not in text] == []


def test_cost_of_a_step_is_shown(book: Path, open_tab: Open, use_command: UseCommand) -> None:
    """`finalize` nie ma kosztu, ale port `Progress` podaje go dla płatnych kroków."""
    runner = use_command(
        replies(
            {"event": "step_finished", "duration_s": 75.0, "cost_usd": 0.5},
            {"event": "result", "data": {**RESULT, "interior": None}},
        )
    )
    app = _ended(_finalize(open_tab(FINALIZE)), _run_of(runner, book))
    assert "1 min 15 s · koszt $0.50" in texts(app)


# --- Cena ------------------------------------------------------------------------------------


def test_price_of_the_book_market_and_chosen_markets(book: Path, open_tab: Open) -> None:
    app = open_tab(PRICE)
    values = [(m.label, m.value) for m in app.metric][-2:]
    assert values == [("Koszt druku (koszt stały)", "2.84 USD"), ("Cena minimalna", "5.68 USD")]
    assert list(app.dataframe[0].value.columns) == ["Cena", "Stawka", "Tantiema", "Uwagi"]

    app.multiselect(key=price_tab.MARKETS_KEY).set_value(["UK", "DE"]).run()
    assert not app.exception
    assert len(app.dataframe) == 2
    text = texts(app)
    assert "GBP" in text and "EUR" in text and "USD" not in text
    assert "Amazon dolicza do nich VAT" in text


def test_price_check_names_the_field(book: Path, open_tab: Open) -> None:
    app = open_tab(PRICE)
    field = app.text_input(key=price_tab.PRICE_KEY)

    field.set_value("12,99").run()
    rows = app.dataframe[0].value
    assert list(rows[rows["Uwagi"] == "Twoja cena"]["Cena"]) == ["12.99"]

    for value, problem in (("3", "Twoja cena 3 USD: poniżej"), ("abc", "Twoja cena: 'abc' to")):
        app.text_input(key=price_tab.PRICE_KEY).set_value(value).run()
        assert problem in texts(app) and not app.dataframe
        assert "--price" not in texts(app)


def test_price_writes_nothing_and_works_during_a_step(book: Path, open_tab: Open) -> None:
    before = {p: p.stat().st_mtime_ns for p in book.rglob("*") if p.is_file()}
    with BookLock(book):
        assert open_tab(PRICE).dataframe
    assert {p: p.stat().st_mtime_ns for p in book.rglob("*") if p.is_file()} == before


def test_price_warnings_and_config_errors_are_on_the_page(
    book: Path, open_tab: Open, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("kdp_studio.services.price.stale", lambda *args: True)
    assert "dane cenowe KDP" in texts(open_tab(PRICE))

    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(tmp_path / "nie ma"))
    assert "brak pliku konfiguracji" in texts(open_tab(PRICE))
