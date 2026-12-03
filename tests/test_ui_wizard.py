"""FR-25, UI-6: nowa książka z formularza i kreator kroków w `AppTest`.

Kontrole i plan woła strona w swoim procesie, bez wywołań API i bez zapisu. Proces kroku
jest fałszywy (`records`): zapisuje żądanie, które dostał, i odpowiada gotowym wynikiem.
Prawdziwe kroki przez przeglądarkę sprawdza scenariusz `@ui` (NFR-14). Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.book_input import load_book_file
from kdp_studio.cli import ExitCode, main
from kdp_studio.services.common import open_book
from tests.fake_step import records, until
from tests.test_cli import BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, new_book_page, redo, step_panel, wizard
from kdp_studio.ui.ideas_tab import IDEAS_TAB, REDO_SELECT_KEY
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts, unescaped

IDEAS = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
PAGES = 12
NAME = BOOK_DIR.name
NEW_URL = "nowa"
Job = Callable[..., Path]


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


def _sent(job: Path) -> dict[str, Any]:
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    data = json.loads(job.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Job]:
    """`job(step, result)`: fałszywy proces kroku; zwraca plik z żądaniem, które dostał."""
    runners: list[StepRunner] = []

    def install(step: str = "images", result: dict[str, Any] | None = None) -> Path:
        path = tmp_path / f"job_{len(runners)}.json"
        events = [{"event": "result", "data": result}] if result else []
        runner = StepRunner(records(path, *events))
        runners.append(runner)
        for module in (step_panel, book_page, redo, wizard, new_book_page):
            monkeypatch.setattr(module, "step_runner", lambda: runner)
        return path

    yield install
    for runner in runners:
        for run in list(runner._runs.values()):
            run.wait(30)


@pytest.fixture
def book() -> Path:
    assert main([*IDEAS, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


def _book_app(monkeypatch: pytest.MonkeyPatch) -> AppTest:
    app = go_to(start_ui(monkeypatch), BOOK_URL)
    app.query_params["book"] = NAME
    app.run()
    assert not app.exception
    return app


def _new_app(monkeypatch: pytest.MonkeyPatch) -> AppTest:
    app = go_to(start_ui(monkeypatch), NEW_URL)
    app.run()
    assert not app.exception
    return app


# --- Formularz nowej książki ------------------------------------------------------------------


def test_form_starts_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _new_app(monkeypatch)
    fields = new_book_page.FIELDS
    assert app.number_input(key=fields["pages"]).value == 30
    assert app.selectbox(key=fields["market"]).value == "US"
    assert app.selectbox(key=fields["format"]).value == "letter"
    assert app.selectbox(key=fields["age"]).value is None  # wiek i styl wybiera użytkownik
    assert app.text_input(key=fields["copyright_owner"]).value == "Test Owner"
    assert app.number_input(key=fields["max_cost"]).value == 5.0
    assert new_book_page.CONFIRM_KEY not in _keys(app)  # najpierw kontrola i plan


def test_errors_are_shown_at_their_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _click(_new_app(monkeypatch), new_book_page.CHECK_KEY)
    errors = [unescaped(str(e.value)) for e in app.error]
    assert any("--theme" in line for line in errors) and any("--age" in line for line in errors)
    assert new_book_page.CONFIRM_KEY not in _keys(app)
    assert not Path("output").exists()


def test_plan_then_book_file_and_ideas_step(monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    sent = job(
        "new-book",
        {
            "book": str(Path("output").resolve() / "lisy_przedszkole_kawaii_letter"),
            "title": "Foxes",
            "pages": PAGES,
            "reserve": 2,
            "cost_usd": 0.01,
        },
    )
    app = _new_app(monkeypatch)
    fields = new_book_page.FIELDS
    app.text_input(key=fields["theme"]).input("Lisy")
    app.selectbox(key=fields["age"]).select("przedszkole")
    app.selectbox(key=fields["style"]).select("kawaii")
    app.number_input(key=fields["pages"]).set_value(PAGES)
    app = _click(app.run(), new_book_page.CHECK_KEY)
    assert not app.error
    rows = app.table[0].value
    assert list(rows["Pozycja"]) == ["pomysły", "weryfikacja"]
    assert {m.label: m.value for m in app.metric}["Wydano dotąd"] == "$0.00"
    assert "lisy_przedszkole_kawaii_letter" in texts(app)
    assert not Path("output").exists() and not Path("ksiazki").exists()  # plan nic nie zapisuje

    # Zmiana pola chowa stary plan.
    app.number_input(key=fields["pages"]).set_value(PAGES + 1)
    app.run()
    assert new_book_page.CONFIRM_KEY not in _keys(app)
    app.number_input(key=fields["pages"]).set_value(PAGES)
    app.run()  # te same wartości co w planie: plan wraca bez ponownej kontroli

    app = _click(app, new_book_page.CONFIRM_KEY)
    data = _sent(sent)
    assert data["step"] == "new-book"
    request = data["request"]
    path = Path(request["config_file"])
    assert path == Path("ksiazki/lisy_przedszkole_kawaii_letter.yaml").resolve()
    values = load_book_file(path).input
    assert (values.theme, values.age, values.style, values.pages) == (
        "Lisy",
        "przedszkole",
        "kawaii",
        PAGES,
    )
    assert values.front_matter is not None and values.cover is not None
    assert request["values"]["output_dir"] == str(Path("output").resolve())


# --- Kreator na stronie książki ---------------------------------------------------------------


def test_wizard_shows_the_first_unfinished_step(
    book: Path, monkeypatch: pytest.MonkeyPatch, job: Job
) -> None:
    sent = job()
    app = _book_app(monkeypatch)
    text = texts(app)
    assert "Pomysły ✓" in text and "Grafiki: teraz" in text
    assert "Strony wstępne: pominięte" in text  # testowe ustawienia: bez kroku stron wstępnych
    app = _click(app, wizard.IMAGES.key("plan"))
    assert len(app.table[0].value) == PAGES
    app = _click(app, wizard.IMAGES.key("confirm"))
    data = _sent(sent)
    assert data["step"] == "images"
    assert data["request"]["book"] == str(book) and data["request"]["redo"] == []


def test_finished_book_says_so(book: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert main(["images", str(book)]) == ExitCode.OK
    assert main(["finalize", str(book)]) == ExitCode.OK
    app = _book_app(monkeypatch)
    assert "Książka jest gotowa" in app.success[0].value
    assert wizard.FINALIZE_KEY not in _keys(app)


def test_finalize_is_free(book: Path, monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    assert main(["images", str(book)]) == ExitCode.OK
    sent = job()
    _click(_book_app(monkeypatch), wizard.FINALIZE_KEY)
    data = _sent(sent)
    assert data["step"] == "finalize" and data["request"]["book"] == str(book)


IMAGES_RESULT = {
    "status": "raw_ready",
    "planned": ["page_01"],
    "ok": ["page_01"],
    "failed": [],
    "rejected": 0,
    "cost_usd": 0.05,
}


def _after_images(book: Path, monkeypatch: pytest.MonkeyPatch, job: Job) -> AppTest:
    job("images", IMAGES_RESULT)
    app = _click(_book_app(monkeypatch), wizard.IMAGES.key("plan"))
    app = _click(app, wizard.IMAGES.key("confirm"))
    until(lambda: step_panel.step_runner().run_of(book) is not None)
    until(lambda: not step_panel.step_runner().run_of(book).running)  # type: ignore[union-attr]
    app.run()
    assert not app.exception
    return app


def test_after_a_step_fix_repeat_or_next(
    book: Path, monkeypatch: pytest.MonkeyPatch, job: Job
) -> None:
    app = _after_images(book, monkeypatch, job)
    keys = _keys(app)
    assert {wizard.FIX_KEY, wizard.REPEAT_KEY, step_panel.CLOSE_KEY} <= keys
    assert app.button(key=step_panel.CLOSE_KEY).label == "Dalej"
    assert wizard.IMAGES.key("plan") not in keys  # wynik czeka na wybór

    # Popraw: karta pomysłów, wynik zostaje.
    app = _click(app, wizard.FIX_KEY)
    assert app.session_state[book_page.TABS_KEY] == IDEAS_TAB
    assert wizard.REPEAT_KEY in _keys(app)

    # Powtórz: wszystkie strony zaznaczone w galerii, wynik znika.
    app = _click(app, wizard.REPEAT_KEY)
    assert app.session_state[book_page.TABS_KEY] == book_page.PAGES_TAB
    assert all(box.value for box in app.checkbox if str(box.key).startswith("redo_page_"))
    assert wizard.REPEAT_KEY not in _keys(app)


def test_next_closes_the_result(book: Path, monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    app = _click(_after_images(book, monkeypatch, job), step_panel.CLOSE_KEY)
    assert wizard.REPEAT_KEY not in _keys(app)
    assert wizard.IMAGES.key("plan") in _keys(app)  # strony wciąż bez grafik


def test_repeat_ideas_selects_the_model_ideas(
    book: Path, monkeypatch: pytest.MonkeyPatch, job: Job
) -> None:
    job("ideas", {"ideas": [], "redone": [], "fresh": [], "cost_usd": 0.0})
    app = _book_app(monkeypatch)
    step_panel.step_runner().start(book, "ideas", _redo_request(book))
    until(lambda: not step_panel.step_runner().run_of(book).running)  # type: ignore[union-attr]
    app.run()
    app = _click(app, wizard.REPEAT_KEY)
    assert app.session_state[book_page.TABS_KEY] == IDEAS_TAB
    ideas = json.loads((book / "ideas.json").read_text(encoding="utf-8"))
    assert app.session_state[REDO_SELECT_KEY] == [idea["id"] for idea in ideas["pages"]]


def _redo_request(book: Path) -> Any:
    from kdp_studio.services.ideas import RedoIdeasRequest

    return RedoIdeasRequest(book=book, ids=["idea_01"])


def test_repeat_front_matter_asks_for_a_new_plan(
    book: Path, monkeypatch: pytest.MonkeyPatch, job: Job
) -> None:
    assert main(["images", str(book)]) == ExitCode.OK
    assert main(["front-matter", str(book)]) == ExitCode.OK
    writer = open_book(book)
    assert writer.manifest.input.front_matter is not None
    writer.manifest.input.front_matter.enabled = True
    writer.save()
    job("front-matter", {"status": "raw_ready", "pages": [], "failed": [], "cost_usd": 0.0})
    app = _book_app(monkeypatch)
    step_panel.step_runner().start(book, "front-matter", _front_request(book))
    until(lambda: not step_panel.step_runner().run_of(book).running)  # type: ignore[union-attr]
    app.run()
    sent = job()
    app = _click(app, wizard.REPEAT_KEY)
    assert "Krok 3: strony wstępne od nowa" in texts(app)
    app = _click(app, wizard.FRONT.key("plan"))
    app = _click(app, wizard.FRONT.key("confirm"))
    data = _sent(sent)
    assert data["step"] == "front-matter" and data["request"]["redo"] is True


def _front_request(book: Path) -> Any:
    from kdp_studio.services.front_matter import FrontMatterRequest

    return FrontMatterRequest(book=book)
