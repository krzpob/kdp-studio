"""FR-25, UI-10: bohaterowie (FR-27) i własne sceny (FR-26) w formularzu nowej książki.

Kontrole i plan woła strona w swoim procesie, bez wywołań API; proces kroku jest fałszywy
(`records`) i zapisuje żądanie, które dostał. Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

from kdp_studio.book_input import character_text, load_book_file, load_character
from kdp_studio.cli import ExitCode, main
from kdp_studio.models import MAX_CHARACTERS, Character
from tests.fake_step import records, until
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, new_book_page, step_panel, story_form
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts, unescaped

LOOK = "a small ginger kitten with a blue scarf"
NEW_URL = "nowa"
TARGET = "lisy_przedszkole_kawaii_letter"
Job = Callable[..., Path]


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Job]:
    """Fałszywy krok `new-book`; zwraca plik z żądaniem, które dostał."""
    runners: list[StepRunner] = []

    def install() -> Path:
        path = tmp_path / f"job_{len(runners)}.json"
        result = {
            "book": str(Path("output").resolve() / TARGET),
            "title": "Foxes",
            "pages": 24,
            "reserve": 2,
            "cost_usd": 0.01,
        }
        runner = StepRunner(records(path, {"event": "result", "data": result}))
        runners.append(runner)
        for module in (step_panel, book_page, new_book_page):
            monkeypatch.setattr(module, "step_runner", lambda: runner)
        return path

    yield install
    for runner in runners:
        for run in list(runner._runs.values()):
            run.wait(30)


def _app(monkeypatch: pytest.MonkeyPatch) -> AppTest:
    app = go_to(start_ui(monkeypatch), NEW_URL)
    app.run()
    assert not app.exception
    fields = new_book_page.FIELDS
    app.text_input(key=fields["theme"]).input("Lisy")
    app.selectbox(key=fields["age"]).select("przedszkole")
    app.selectbox(key=fields["style"]).select("kawaii")
    app.number_input(key=fields["pages"]).set_value(24)
    return _run(app)


def _run(app: AppTest) -> AppTest:
    app.run()
    assert not app.exception
    return app


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click()
    return _run(app)


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


def _errors(app: AppTest) -> list[str]:
    return [unescaped(str(e.value)) for e in app.error]


def _sent_file(job: Path) -> Path:
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    return Path(json.loads(job.read_text(encoding="utf-8"))["request"]["config_file"])


def _character(app: AppTest, number: int, look: str, name: str = "") -> AppTest:
    app.text_area(key=story_form.row_key(number, "look")).input(look)
    app.text_input(key=story_form.row_key(number, "name")).input(name)
    return _run(app)


def test_character_goes_to_the_book_file(monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    sent = job()
    app = _click(_app(monkeypatch), story_form.ADD_KEY)
    app = _character(app, 1, LOOK, "Feliks")
    app.text_input(key=story_form.row_key(1, "personality")).input("curious")
    app = _click(_run(app), new_book_page.CHECK_KEY)
    assert not app.error
    assert "Bohaterowie" in texts(app) and "Feliks (the small ginger kitten)" in texts(app)

    app.text_input(key=story_form.row_key(1, "personality")).input("brave")
    app = _run(app)  # zmiana bohatera chowa plan
    assert new_book_page.CONFIRM_KEY not in _keys(app)
    app.text_input(key=story_form.row_key(1, "personality")).input("curious")
    app = _click(_run(app), new_book_page.CONFIRM_KEY)
    values = load_book_file(_sent_file(sent)).input
    assert values.characters == [Character(look=LOOK, name="Feliks", personality="curious")]


def test_character_errors_stay_under_the_section(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _click(_app(monkeypatch), story_form.ADD_KEY)
    app = _character(app, 1, "Feliks the ginger kitten", "Feliks")
    app = _click(app, new_book_page.CHECK_KEY)
    errors = _errors(app)
    assert any(e.startswith("--character: bohater 1: wygląd zawiera imię") for e in errors)
    assert new_book_page.CONFIRM_KEY not in _keys(app)

    # Pusty wiersz to bohater bez wyglądu: numer w błędzie to numer wiersza.
    app = _click(app, story_form.ADD_KEY)
    app = _character(app, 1, LOOK, "Feliks")
    app = _click(app, new_book_page.CHECK_KEY)
    errors = _errors(app)
    assert any(e.startswith("--character: bohater 2: look: brak wymaganego pola") for e in errors)
    assert new_book_page.CONFIRM_KEY not in _keys(app)
    assert not Path("output").exists()


def test_at_most_three_characters_and_remove_shifts_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app(monkeypatch)
    for number in range(1, MAX_CHARACTERS + 1):
        app = _click(app, story_form.ADD_KEY)
        app = _character(app, number, f"character look {number}")
    assert app.button(key=story_form.ADD_KEY).disabled
    app = _click(app, story_form.row_key(1, "remove"))
    looks = [app.text_area(key=story_form.row_key(n, "look")).value for n in (1, 2)]
    assert looks == ["character look 2", "character look 3"]
    assert story_form.row_key(3, "look") not in {str(t.key) for t in app.text_area}
    assert not app.button(key=story_form.ADD_KEY).disabled


def test_upload_fills_a_row(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch)
    text = character_text(Character(look=LOOK, name="Feliks")).encode()
    app.file_uploader(key=story_form.UPLOAD_KEY).set_value(("feliks.md", text, "text/markdown"))
    app = _run(app)
    assert app.text_area(key=story_form.row_key(1, "look")).value == LOOK
    assert app.text_input(key=story_form.row_key(1, "name")).value == "Feliks"

    app.file_uploader(key=story_form.UPLOAD_KEY).set_value(("zly.md", b"Feliks", "text/markdown"))
    app = _run(app)
    assert any("zly.md: tekst bez nagłówka" in e for e in _errors(app))


def test_library_save_choose_and_book_file(monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    sent = job()
    app = _click(_app(monkeypatch), story_form.ADD_KEY)
    app = _character(app, 1, LOOK, "Feliks")
    app = _click(app, story_form.row_key(1, "save"))
    library = Path("postacie").resolve()
    assert load_character(library / "feliks.md") == Character(look=LOOK, name="Feliks")

    # Inny bohater pod tą samą nazwą pliku: zapis dopiero po potwierdzeniu.
    app = _character(app, 1, "a ginger cat", "Feliks")
    app = _click(app, story_form.row_key(1, "save"))
    assert load_character(library / "feliks.md").look == LOOK
    app = _click(app, story_form.row_key(1, "keep"))
    assert story_form.row_key(1, "overwrite_confirm") not in _keys(app)
    app = _click(app, story_form.row_key(1, "save"))
    app = _click(app, story_form.row_key(1, "overwrite_confirm"))
    assert load_character(library / "feliks.md").look == "a ginger cat"

    # Z biblioteki do nowego wiersza; w pliku parametrów jako odnośnik do pliku.
    app = _click(app, story_form.row_key(1, "remove"))
    app.selectbox(key=story_form.LIBRARY_KEY).select("feliks.md")
    app = _run(app)
    assert app.text_area(key=story_form.row_key(1, "look")).value == "a ginger cat"
    app = _click(app, new_book_page.CHECK_KEY)
    app = _click(app, new_book_page.CONFIRM_KEY)
    path = _sent_file(sent)
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["characters"] == [
        {"file": "../postacie/feliks.md"}
    ]
    assert load_book_file(path).input.characters == [Character(look="a ginger cat", name="Feliks")]


def _scenes(count: int) -> bytes:
    data = [{"title": f"Scena {i}", "scene": f"Lisek {i} w lesie"} for i in range(1, count + 1)]
    return yaml.safe_dump(data, allow_unicode=True).encode()


def test_own_scenes_from_a_file_and_the_table(monkeypatch: pytest.MonkeyPatch, job: Job) -> None:
    sent = job()
    app = _app(monkeypatch)
    app.toggle(key=story_form.SCENES_ON).set_value(True)
    app = _run(app)
    app.file_uploader(key=story_form.SCENES_UPLOAD).set_value(
        ("sceny.yaml", _scenes(24), "application/yaml")
    )
    app = _run(app)
    assert any(n.value == 24 and n.disabled for n in app.number_input)  # stron = scen

    # Poprawka w tabeli i nowy wiersz bez sceny: błąd wskazuje wiersz.
    app.session_state[story_form.SCENES_TABLE] = {
        "edited_rows": {0: {"title": "Poranek"}},
        "added_rows": [{"title": "Wieczór"}],
        "deleted_rows": [],
    }
    app = _click(_run(app), new_book_page.CHECK_KEY)
    errors = _errors(app)
    assert any(e.startswith("--scenes: scena 25: scene:") for e in errors), errors
    assert new_book_page.CONFIRM_KEY not in _keys(app)

    app.session_state[story_form.SCENES_TABLE] = {
        "edited_rows": {0: {"title": "Poranek"}},
        "added_rows": [],
        "deleted_rows": [23],
    }
    app = _click(_run(app), new_book_page.CHECK_KEY)
    assert not app.error
    assert list(app.table[0].value["Pozycja"]) == ["tłumaczenie scen", "weryfikacja"]
    app = _click(app, new_book_page.CONFIRM_KEY)
    values = load_book_file(_sent_file(sent)).input
    assert values.scenes is not None and len(values.scenes) == 23
    assert values.scenes[0].title == "Poranek" and values.pages is None


def test_scenes_survive_switching_off(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app(monkeypatch)
    app.toggle(key=story_form.SCENES_ON).set_value(True)
    app = _run(app)
    app.session_state[story_form.SCENES_TABLE] = {
        "edited_rows": {},
        "added_rows": [{"title": "Las", "scene": "Lisek w lesie"}],
        "deleted_rows": [],
    }
    app = _run(app)
    app.toggle(key=story_form.SCENES_ON).set_value(False)
    app = _run(app)
    assert app.number_input(key=new_book_page.FIELDS["pages"]).value == 24  # liczba z pola
    app.toggle(key=story_form.SCENES_ON).set_value(True)
    app = _run(app)
    assert any(n.value == 1 and n.disabled for n in app.number_input)


def test_scene_characters_must_be_the_books(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _click(_app(monkeypatch), story_form.ADD_KEY)
    app = _character(app, 1, LOOK, "Feliks")
    app.toggle(key=story_form.SCENES_ON).set_value(True)
    app = _run(app)
    app.session_state[story_form.SCENES_TABLE] = {
        "edited_rows": {},
        "added_rows": [
            {"title": "Las", "scene": "Lisek w lesie", "characters": ["Feliks"]},
            {"title": "Rzeka", "scene": "Lisek nad rzeką", "characters": ["Bruno"]},
        ],
        "deleted_rows": [],
    }
    app = _click(_run(app), new_book_page.CHECK_KEY)
    assert any(e.startswith("--scenes: scena 2: nieznany bohater „Bruno”") for e in _errors(app))


def test_book_header_shows_its_characters(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    feliks = tmp_path / "feliks.md"
    feliks.write_text(character_text(Character(look=LOOK, name="Feliks")), encoding="utf-8")
    args = ["ideas", "--theme", "Lisy", "--age", "przedszkole", "--style", "kawaii"]
    assert (
        main([*args, "--pages", "12", "--character", f"@{feliks}", "--no-review-ideas"])
        == ExitCode.OK
    )
    (book,) = Path("output").iterdir()
    app = go_to(start_ui(monkeypatch), BOOK_URL)
    app.query_params["book"] = book.name
    app = _run(app)
    assert f"**Feliks**: {LOOK}" in texts(app)
