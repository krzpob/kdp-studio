"""FR-25, UI-11: „Dodaj strony” na stronie książki w `AppTest` (FR-32).

Plan liczy usługa w procesie strony, bez wywołań API; krok `pages` startuje dopiero po
potwierdzeniu. Proces kroku jest tu fałszywy (`records`): zapisuje żądanie, które dostał.
Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import yaml

from kdp_studio.cli import ExitCode, main
from kdp_studio.services.state import book_state
from tests.conftest import more_ideas
from tests.fake_step import records, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import add_pages, book_page, redo, step_panel
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

KIND = add_pages.ADD_PAGES
Open = Callable[[str], AppTest]
RESULT = {
    "pages": ["page_04"],
    "from_reserve": ["idea_04"],
    "new_ideas": [],
    "reserve_added": 0,
    "pages_before": 3,
    "pages_after": 4,
    "cost_usd": 0.0,
    "notes": [],
}


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", "3"]) == ExitCode.OK
    return BOOK_DIR.resolve()


@pytest.fixture
def open_tab(monkeypatch: pytest.MonkeyPatch) -> Open:
    def show(name: str) -> AppTest:
        app = go_to(start_ui(monkeypatch), BOOK_URL)
        app.query_params["book"] = name
        app.session_state[book_page.TABS_KEY] = book_page.PAGES_TAB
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
    for target in (BOOK_DIR.resolve(), Path("output/przygody_liska_przedszkole_kawaii_letter")):
        run = runner.run_of(target.resolve())
        if run is not None:
            run.wait(30)


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


def _files(book: Path) -> dict[str, bytes]:
    return {str(p.relative_to(book)): p.read_bytes() for p in book.rglob("*") if p.is_file()}


def _sent(job: Path) -> dict[str, object]:
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    data = json.loads(job.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def test_plan_with_effects_then_confirm_starts_the_pages_step(
    book: Path, open_tab: Open, job: Path
) -> None:
    before = _files(book)
    app = open_tab(BOOK_DIR.name)
    assert "Dodaj strony" in [e.label for e in app.expander]
    app.number_input(key=add_pages.COUNT_KEY).set_value(2).run()
    app = _click(app, KIND.key("plan"))
    assert list(app.table[0].value["Pozycja"]) == ["nowe pomysły"]
    text = texts(app)
    assert "Nowe strony: page_04–page_05" in text
    assert "Pomysły z zapasu, bez kosztu: idea_04." in text
    assert "Margines przy grzbiecie bez zmian" in text
    assert "Potwierdź: dodaj strony za $" in str(app.button(key=KIND.key("confirm")).label)
    assert _files(book) == before  # plan niczego nie zapisuje

    _click(app, KIND.key("confirm"))
    sent = _sent(job)
    assert sent["step"] == "pages"
    request = sent["request"]
    assert isinstance(request, dict)
    assert request["add"] == 2 and request["book"] == str(book)


def test_reserve_only_is_a_free_step(book: Path, open_tab: Open, job: Path) -> None:
    ideas = json.loads((book / "ideas.json").read_text(encoding="utf-8"))
    first = len(ideas["pages"]) + 1
    for i, idea in enumerate(more_ideas(3, 100), start=first):
        ideas["pages"].append({"id": f"idea_{i:02d}", **idea})
    (book / "ideas.json").write_text(json.dumps(ideas), encoding="utf-8")
    app = _click(open_tab(BOOK_DIR.name), KIND.key("plan"))
    assert "dopisanie stron nic nie kosztuje" in texts(app)
    confirm = app.button(key=KIND.key("confirm"))
    assert "bez kosztu" in str(confirm.label) and not confirm.disabled


def test_published_book_has_no_frame(book: Path, open_tab: Open) -> None:
    assert main(["published", str(book), "--asin", "B0ABCDEFGH"]) == ExitCode.OK
    app = open_tab(BOOK_DIR.name)
    assert "Dodaj strony" not in [e.label for e in app.expander]
    assert KIND.key("plan") not in _keys(app)


def test_count_field_stops_before_100_images(book: Path, open_tab: Open) -> None:
    app = open_tab(BOOK_DIR.name)
    assert app.number_input(key=add_pages.COUNT_KEY).max == 96  # 3 + 96 = 99 grafik


def test_own_scenes_book_adds_new_scenes(open_tab: Open, job: Path) -> None:
    scenes = Path("sceny.yaml")
    scenes.write_text(
        yaml.safe_dump(
            [{"title": t, "scene": f"Lisek {t}", "elements": []} for t in ("las", "rzeka", "góry")],
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    base = ["ideas", "--theme", "Przygody liska", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*base, "--scenes", str(scenes)]) == ExitCode.OK
    name = "przygody_liska_przedszkole_kawaii_letter"
    assert book_state(Path("output") / name).manifest.input.scenes

    app = open_tab(name)
    assert add_pages.COUNT_KEY not in {str(n.key) for n in app.number_input}
    app = _click(app, KIND.key("plan"))
    assert "--add-scenes: lista scen jest pusta" in texts(app)
    app = _click(app, KIND.key("cancel"))

    app.session_state[add_pages.SCENES.table] = {
        "edited_rows": {},
        "added_rows": [{"title": "Łąka", "scene": "Lisek na łące", "elements": "kwiat, motyl"}],
        "deleted_rows": [],
    }
    app.run()
    app = _click(app, KIND.key("plan"))
    assert list(app.table[0].value["Pozycja"]) == ["tłumaczenie scen"]
    _click(app, KIND.key("confirm"))
    request = _sent(job)["request"]
    assert isinstance(request, dict)
    assert request["scenes"] == [
        {
            "title": "Łąka",
            "scene": "Lisek na łące",
            "elements": ["kwiat", "motyl"],
            "characters": [],
        }
    ]
