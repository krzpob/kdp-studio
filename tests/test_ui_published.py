"""FR-28, UI-8: opublikowana książka w `AppTest`: formularz „Opublikowano”, znacznik „w sprzedaży”
i blokady na kartach. Wymaga dodatku `ui` (w CI osobne zadanie)."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from tests.test_cli import BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")


from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, ideas_tab, published, step_panel
from kdp_studio.ui.published import force_key
from tests.test_ui_cover_aplus import (  # noqa: F401  (fikstury)
    Job,
    Open,
    _click,
    _sent,
    book,
    job,
    naive_cmyk,
    open_tab,
)
from tests.ui_app import texts

ASIN = "B0TEST0001"


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _success(app: AppTest) -> str:
    return "\n".join(str(e.value) for e in app.success)


@pytest.fixture
def sold(book: Path) -> Path:  # noqa: F811
    assert main(["cover", str(BOOK_DIR), "--no-color", "--no-select-pages"]) == ExitCode.OK
    assert main(["published", str(BOOK_DIR), "--asin", ASIN, "--date", "2026-12-01"]) == 0
    return book


def test_form_saves_the_entry(book: Path, open_tab: Open) -> None:  # noqa: F811
    app = open_tab(book_page.PAGES_TAB)
    app = _click(app, published.OPEN)
    assert app.date_input(key=published.DATE).value == date.today()
    title = json.loads((BOOK_DIR / "ideas.json").read_text(encoding="utf-8"))["book"]["title"]
    assert title in texts(app) and "interior.pdf: gotowy" in texts(app)
    app.text_input(key=published.ASIN).input("zly")
    app.text_input(key=published.ISBN).input("123")
    app = _click(app, published.SAVE)
    assert "--asin: 10 wielkich liter" in texts(app) and "--isbn:" in texts(app)
    assert _manifest().get("published") is None
    app.text_input(key=published.ASIN).input(ASIN)
    app.text_input(key=published.ISBN).input("978-0-306-40615-7")
    app = _click(app, published.SAVE)
    entry = _manifest()["published"]
    assert entry["asin"] == ASIN and entry["isbn"] == "9780306406157"
    assert published.SAVE not in {str(b.key) for b in app.button}  # formularz zamknięty
    assert "w sprzedaży" in texts(app) and f"https://amazon.com/dp/{ASIN}" in texts(app)
    assert "Wpis publikacji zapisany" in _success(app)


def test_edit_and_remove(sold: Path, open_tab: Open) -> None:  # noqa: F811
    app = open_tab(book_page.PAGES_TAB)
    assert published.OPEN not in {str(b.key) for b in app.button}
    app = _click(app, published.EDIT)
    assert app.text_input(key=published.ASIN).value == ASIN
    assert app.date_input(key=published.DATE).value == date(2026, 12, 1)
    app.text_input(key=published.ISBN).input("0-306-40615-2")
    app = _click(app, published.SAVE)
    assert _manifest()["published"]["isbn"] == "9780306406157"
    assert "Wpis publikacji poprawiony" in _success(app)
    app = _click(app, published.REMOVE_CONFIRM)
    assert _manifest().get("published") is None
    assert published.OPEN in {str(b.key) for b in app.button}


def test_title_is_read_only(sold: Path, open_tab: Open) -> None:  # noqa: F811
    app = open_tab(book_page.METADATA_TAB)
    app.session_state[ideas_tab.METADATA_EDIT] = True
    app.run()
    assert app.text_input(key=ideas_tab.META_KEYS["title"]).disabled
    assert app.text_input(key=ideas_tab.META_KEYS["subtitle"]).disabled
    assert not app.text_area(key=ideas_tab.META_KEYS["keywords"]).disabled
    assert "tytułu i podtytułu nie zmienisz" in texts(app)


def test_finalize_with_other_printing_needs_force(sold: Path, open_tab: Open, job: Job) -> None:  # noqa: F811
    sent = job()
    app = open_tab(book_page.FINALIZE_TAB)
    assert not app.button(key=step_panel.FINALIZE_KEY).disabled  # ten sam druk: bez blokady
    app.radio(key=step_panel.SIDED_KEY).set_value(False).run()
    assert app.button(key=step_panel.FINALIZE_KEY).disabled
    app.checkbox(key=force_key("finalize")).check().run()
    _click(app, step_panel.FINALIZE_KEY)
    request = _sent(sent)["request"]
    assert request["force"] is True and request["values"]["single_sided"] is False


def test_cover_needs_force(sold: Path, open_tab: Open, job: Job) -> None:  # noqa: F811
    sent = job()
    app = open_tab(book_page.COVER_TAB)
    kind = "cover"
    assert app.button(key=f"{kind}_plan").disabled
    app.toggle(key=f"{kind}_color").set_value(False)
    app.toggle(key=f"{kind}_select").set_value(False)
    app.checkbox(key=force_key(kind)).check().run()
    app = _click(app, f"{kind}_plan")
    assert not app.error, texts(app)
    _click(app, f"{kind}_confirm")
    assert _sent(sent)["request"]["force"] is True
