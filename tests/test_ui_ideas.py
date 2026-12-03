"""FR-25, UI-5: poprawki pomysłów i opisu oraz nowe pomysły od modelu w `AppTest`.

Tabela i formularz zapisują `ideas.json` usługą `save_ideas()` w procesie strony; nowe pomysły
(`ideas --redo`) startują w procesie kroku dopiero po planie i potwierdzeniu. Proces kroku jest
tu fałszywy (`records`). Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.listing import DESCRIPTION_FILE
from kdp_studio.pipeline.output import IDEAS_FILE
from tests.fake_step import records, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)
from tests.test_steps import IDEAS as STEP_1

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, ideas_tab, redo, step_panel
from kdp_studio.ui.ideas_tab import (
    FREE_TABLE,
    IDEAS,
    IDEAS_TAB,
    LOCKED_TABLE,
    META_KEYS,
    METADATA_EDIT,
    METADATA_SAVE,
    REDO_SELECT_KEY,
    SAVE_KEY,
)
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

PAGES = 3
NAME = BOOK_DIR.name
Open = Callable[[str], AppTest]
RESULT = {
    "ideas": [{"id": "idea_02", "title": "Bike", "scene": "A dino rides", "page": "page_02"}],
    "redone": ["page_02"],
    "fresh": [],
    "cost_usd": 0.01,
}


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


@pytest.fixture
def open_tab(monkeypatch: pytest.MonkeyPatch) -> Open:
    def show(tab: str) -> AppTest:
        app = go_to(start_ui(monkeypatch), BOOK_URL)
        app.query_params["book"] = NAME
        app.session_state[book_page.TABS_KEY] = tab
        app.run()
        assert not app.exception
        return app

    return show


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    path = tmp_path / "job.json"
    runner = StepRunner(records(path, {"event": "result", "data": RESULT}))
    for module in (step_panel, book_page, redo):
        monkeypatch.setattr(module, "step_runner", lambda: runner)
    yield path
    run = runner.run_of(BOOK_DIR.resolve())
    if run is not None:
        run.wait(30)


def _ideas(book: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((book / IDEAS_FILE).read_text(encoding="utf-8"))
    return data


def _edit(app: AppTest, table: str, rows: dict[str, dict[str, Any]]) -> AppTest:
    app.session_state[table] = {"edited_rows": rows, "added_rows": [], "deleted_rows": []}
    app.run()
    assert not app.exception
    return app


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


# --- Tabela pomysłów ------------------------------------------------------------------------


def test_drawn_pages_have_a_read_only_scene(book: Path, open_tab: Open) -> None:
    app = open_tab(IDEAS_TAB)
    tables = {str(t.key): t for t in app.data_editor}
    assert set(tables) == {LOCKED_TABLE, FREE_TABLE}
    locked = tables[LOCKED_TABLE].value
    assert list(locked["page"]) == ["page_01", "page_02", "page_03"]
    assert set(tables[FREE_TABLE].value["page"]) == {ideas_tab.RESERVE}
    assert app.button(key=SAVE_KEY).disabled  # nic jeszcze nie poprawiono


def test_only_ideas_without_images_are_free(open_tab: Open) -> None:
    assert main([*STEP_1, "--pages", str(PAGES)]) == ExitCode.OK
    app = open_tab(IDEAS_TAB)
    assert [str(t.key) for t in app.data_editor] == [FREE_TABLE]
    assert list(app.data_editor[0].value["page"])[:PAGES] == ["page_01", "page_02", "page_03"]


def test_saved_edits_go_to_ideas_json(book: Path, open_tab: Open) -> None:
    app = _edit(
        open_tab(IDEAS_TAB),
        LOCKED_TABLE,
        {"1": {"title": "Nowy tytuł", "elements": "kite, sun", "characters": 2}},
    )
    app = _edit(app, FREE_TABLE, {"0": {"scene": "A dinosaur reads a map", "setting": ""}})
    app = _click(app, SAVE_KEY)
    pages = _ideas(book)["pages"]
    assert (pages[1]["title"], pages[1]["elements"], pages[1]["characters"]) == (
        "Nowy tytuł",
        ["kite", "sun"],
        2,
    )
    assert pages[PAGES]["scene"] == "A dinosaur reads a map"
    assert pages[PAGES]["setting"] is None
    assert [str(alert.proto.title) for alert in app.success] == ["Zapisano"]
    # Nowa suma pliku: tabele zaczynają od zapisanej treści, bez starych poprawek.
    assert app.button(key=SAVE_KEY).disabled


def test_errors_are_shown_and_edits_stay(book: Path, open_tab: Open) -> None:
    before = (book / IDEAS_FILE).read_bytes()
    app = _edit(open_tab(IDEAS_TAB), LOCKED_TABLE, {"0": {"title": ""}})
    app = _click(app, SAVE_KEY)
    assert app.error
    assert "idea_01: title:" in texts(app)
    assert (book / IDEAS_FILE).read_bytes() == before
    assert not app.button(key=SAVE_KEY).disabled  # poprawka czeka na następną próbę


def test_file_changed_elsewhere_drops_old_edits(book: Path, open_tab: Open) -> None:
    app = _edit(open_tab(IDEAS_TAB), LOCKED_TABLE, {"0": {"title": "Mój"}})
    data = _ideas(book)
    data["pages"][0]["title"] = "Z edytora"
    (book / IDEAS_FILE).write_text(json.dumps(data), encoding="utf-8")
    app.run()
    assert app.button(key=SAVE_KEY).disabled
    assert app.data_editor[0].value["title"].iloc[0] == "Z edytora"


def test_busy_book_cannot_be_edited(book: Path, open_tab: Open) -> None:
    with BookLock(book):
        app = open_tab(IDEAS_TAB)
        assert app.button(key=SAVE_KEY).disabled
        assert app.multiselect(key=REDO_SELECT_KEY).disabled


# --- Nowe pomysły od modelu ------------------------------------------------------------------


def test_redo_after_plan_and_confirmation(book: Path, open_tab: Open, job: Path) -> None:
    app = open_tab(IDEAS_TAB)
    assert "Zaznacz pomysły do wymiany" in texts(app)
    app.multiselect(key=REDO_SELECT_KEY).select("idea_02").run()
    app.toggle(key=IDEAS.key("review")).set_value(False).run()
    assert IDEAS.key("confirm") not in _keys(app)
    app = _click(app, IDEAS.key("plan"))
    rows = app.table[0].value
    assert list(rows["Pozycja"]) == ["idea_02"]
    assert list(rows["Wywołania"]) == ["wywołania modelu tekstowego 1 (do 3)"]
    assert "idea_02 (page_02): stara grafika zostaje" in texts(app)
    assert not job.exists()

    app = _click(app, IDEAS.key("confirm"))
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    sent = json.loads(job.read_text(encoding="utf-8"))
    assert sent["step"] == "ideas"
    assert sent["request"]["ids"] == ["idea_02"]
    assert sent["request"]["values"]["review_ideas"] is False
    assert app.multiselect(key=REDO_SELECT_KEY).value == []


def test_own_scenes_are_not_offered(book: Path, open_tab: Open) -> None:
    data = _ideas(book)
    data["pages"][1]["source"] = "user"
    (book / IDEAS_FILE).write_text(json.dumps(data), encoding="utf-8")
    app = open_tab(IDEAS_TAB)
    assert "idea_02" not in app.multiselect(key=REDO_SELECT_KEY).options


# --- Metadane i opis -------------------------------------------------------------------------


def _metadata(open_tab: Open) -> AppTest:
    app = open_tab(book_page.METADATA_TAB)
    app.session_state[METADATA_EDIT] = True
    app.run()
    assert not app.exception
    return app


def test_metadata_form_rebuilds_the_description(book: Path, open_tab: Open) -> None:
    app = _metadata(open_tab)
    assert app.text_input(key=META_KEYS["title"]).value == _ideas(book)["book"]["title"]
    app.text_input(key=META_KEYS["title"]).set_value("Wesołe dinozaury")
    app.text_area(key=META_KEYS["benefits"]).set_value("Big pages\n\nThick lines")
    app = _click(app, METADATA_SAVE)
    saved = _ideas(book)["book"]
    assert saved["title"] == "Wesołe dinozaury"
    assert saved["benefits"] == ["Big pages", "Thick lines"]
    html = (book / DESCRIPTION_FILE).read_text(encoding="utf-8")
    assert html.startswith("<b>Wesołe dinozaury</b>")
    assert [str(alert.proto.title) for alert in app.success] == ["Zapisano"]
    assert app.text_input(key=META_KEYS["title"]).value == "Wesołe dinozaury"


def test_metadata_errors_keep_the_form(book: Path, open_tab: Open) -> None:
    app = _metadata(open_tab)
    app.text_input(key=META_KEYS["headline"]).set_value('Hi <a href="x">you</a>')
    app = _click(app, METADATA_SAVE)
    assert "niedozwolony znacznik" in texts(app)
    assert app.text_input(key=META_KEYS["headline"]).value == 'Hi <a href="x">you</a>'
