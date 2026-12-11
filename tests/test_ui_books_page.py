"""FR-25, UI-1: lista książek w `AppTest`. Wymaga dodatku `ui` (w CI osobne zadanie)."""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.aplus_models import AplusInfo
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.manifest import CoverInfo, PageStatus
from kdp_studio.ui import labels
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, books_page
from tests.ui_app import click, links, new_session, start_ui, texts

NEW_BOOK = "Nowa książka"

OUTPUT = BOOK_DIR.parent
BACK = "Wszystkie książki"
Change = Callable[[dict[str, Any]], None]


@pytest.fixture
def template(tmp_path: Path) -> Path:
    """Książka po kroku 1, z której powstają książki testu; `output/` jest pusty."""
    assert main(["ideas", *BASE[1:], "--pages", "5"]) == ExitCode.OK
    moved = tmp_path / "wzor"
    BOOK_DIR.rename(moved)
    return moved


def _book(template: Path, name: str, theme: str, change: Change = lambda data: None) -> Path:
    book = OUTPUT / name
    shutil.copytree(template, book)
    path = book / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["input"]["theme"] = theme
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")
    return book


def _broken(name: str) -> None:
    (OUTPUT / name).mkdir()
    (OUTPUT / name / "manifest.json").write_text("{", encoding="utf-8")


@pytest.fixture
def three_books(template: Path) -> None:
    """Trzy książki i jedna z uszkodzonym manifestem, alfabetycznie pierwsza."""

    def set_to(status: str, day: int, cost: float) -> Change:
        updated = f"2026-11-{day}T10:00:00+00:00"
        return lambda data: data.update(status=status, updated_at=updated, cost_usd=cost)

    _book(template, "b1", "Zebry", set_to("completed", 20, 1.5))
    _book(template, "b2", "Świnki", set_to("partial", 25, 0.5))
    _book(template, "b3", "Tygrysy", set_to("completed", 10, 3.0))
    _broken("a_zepsuta")


def book_links(app: AppTest) -> list[str]:
    """Linki do książek, bez linku do formularza nowej książki (UI-6)."""
    return [label for label in links(app) if label != NEW_BOOK]


def _open(monkeypatch: pytest.MonkeyPatch, start: str | None = None) -> AppTest:
    app = start_ui(monkeypatch, start).run()
    assert not app.exception
    return app


def test_every_cover_and_aplus_status_has_a_label() -> None:
    cover = CoverInfo.model_fields["status"].annotation
    aplus = AplusInfo.model_fields["status"].annotation
    assert set(labels.COVER_STATUS) == set(get_args(cover))
    assert set(labels.APLUS_STATUS) == set(get_args(aplus))
    assert set(books_page.PAGE_COUNTS) == set(get_args(PageStatus))


# --- Zawartość -------------------------------------------------------------------------------


def test_list_follows_the_manifest(template: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def change(data: dict[str, Any]) -> None:
        for page, status in zip(data["pages"], ["ok", "ok", "raw_ok", "failed"], strict=False):
            page["status"] = status
        data.update(status="partial", cost_usd=1.234, updated_at="2026-11-20T10:00:00+00:00")
        data["input"].update(market="DE", single_sided=False, max_cost=6)
        data["description"]["chars"] = 1234
        data["pricing"] = {
            "market": "DE",
            "currency": "EUR",
            "pages_in_book": 24,
            "printing_cost": "2.48",
            "min_price": "4.96",
            "threshold_price": "9.99",
            "royalty_at_threshold": "3.51",
            "checked": "2026-11-01",
        }
        data["cover"] = {
            "status": "qa_failed",
            "geometry": {},
            "front_page": "page_01",
            "thumbnails": [],
            "selection": "default",
            "title": "T",
            "subtitle": "P",
            "spine_text": False,
        }
        data["aplus"] = {"status": "partial", "created_at": "2026-11-20", "modules": []}

    _book(template, "lisy", "Lisy *i* $100", change)
    app = _open(monkeypatch)
    text = texts(app)

    assert book_links(app) == ["Lisy *i* $100"]
    assert "output · 1 książka" in text
    assert "[niekompletna]" in text
    assert f"lisy · zmieniona {labels.local_time('2026-11-20T10:00:00+00:00')}" in text
    assert "przedszkole, kawaii, letter" in text
    assert "DE, dwustronny" in text
    assert "gotowe 2, surowe 1, czekające 1, nieudane 1" in text
    assert "$1.23, limit $6.00" in text
    assert "[gotowa, ale QA jej nie zaliczyło]" in text and "[niekompletne]" in text
    assert "1234 / 4000 znaków" in text
    assert "od 4.96 EUR, przy 9.99 tantiema 3.51" in text
    assert "[brak]" not in text and "trwa krok" not in text


def test_parts_not_made_yet(template: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def change(data: dict[str, Any]) -> None:  # jak stary manifest
        data["description"] = None
        del data["input"]["max_cost"], data["input"]["single_sided"]

    book = _book(template, "lisy", "Lisy", change)
    with BookLock(book):
        text = texts(_open(monkeypatch))
    assert text.count("[brak]") == 3  # okładka, A+ i opis
    assert (
        "[nie policzona (price albo finalize)]" in text
        and "limit z settings.yaml" in text
        and "jednostronny" in text
    )
    assert "[trwa krok]" in text


def test_broken_manifest_does_not_stop_the_list(
    three_books: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _open(monkeypatch)
    assert book_links(app) == ["Świnki", "Zebry", "Tygrysy", "a_zepsuta"]
    assert len(app.error) == 1 and "niepoprawny" in app.error[0].value
    assert "4 książki" in texts(app) and "[uszkodzony manifest]" in texts(app)


def test_empty_output_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _open(monkeypatch)
    assert "nie ma książek" in texts(app) and not book_links(app) and not app.multiselect
    assert NEW_BOOK in links(app)  # UI-6: pierwsza książka bez terminala


# --- Sortowanie i filtr ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("order", "expected"),
    [
        (books_page.BY_CHANGE, ["Świnki", "Zebry", "Tygrysy", "a_zepsuta"]),
        (books_page.BY_THEME, ["Świnki", "Tygrysy", "Zebry", "a_zepsuta"]),
        (books_page.BY_COST, ["Tygrysy", "Zebry", "Świnki", "a_zepsuta"]),
    ],
)
def test_order(
    order: str, expected: list[str], three_books: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _open(monkeypatch)
    app.selectbox(key=books_page.SORT_KEY).select(order).run()
    assert book_links(app) == expected


def test_status_filter(three_books: None, monkeypatch: pytest.MonkeyPatch) -> None:
    app = _open(monkeypatch)
    status = app.multiselect(key=books_page.STATUS_KEY)
    assert status.options == [label for _, label in books_page.STATUS_LABELS.values()]

    status.select("completed").run()
    assert book_links(app) == ["Zebry", "Tygrysy"]
    app.multiselect(key=books_page.STATUS_KEY).select(books_page.BROKEN).run()
    assert book_links(app) == ["Zebry", "Tygrysy", "a_zepsuta"]

    app.multiselect(key=books_page.STATUS_KEY).set_value(["failed"]).run()
    assert not book_links(app) and "Żadna książka nie spełnia wybranych warunków" in texts(app)


def test_published_filter_and_badge(template: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """FR-28: znacznik „w sprzedaży” i filtr opublikowane / w przygotowaniu."""
    entry = {
        "asin": "B0TEST0001",
        "market": "US",
        "date": "2026-12-01",
        "title": "Dinos",
        "subtitle": "",
        "pages_in_book": 26,
    }
    _book(template, "b1", "Zebry", lambda data: data.update(published=entry))
    _book(template, "b2", "Świnki")
    app = _open(monkeypatch)
    assert "w sprzedaży" in texts(app) and "ASIN B0TEST0001, od 2026-12-01" in texts(app)
    app.selectbox(key=books_page.PUBLISHED_KEY).select(books_page.ON_SALE).run()
    assert book_links(app) == ["Zebry"]
    app.selectbox(key=books_page.PUBLISHED_KEY).select(books_page.IN_PROGRESS).run()
    assert book_links(app) == ["Świnki"]


# --- Przejścia między stronami ---------------------------------------------------------------


def test_every_book_opens_and_the_list_keeps_its_filter(
    three_books: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _open(monkeypatch)
    for label, name in {"Świnki": "b2", "Zebry": "b1", "Tygrysy": "b3"}.items():
        click(app, label)
        assert app.query_params["book"] == name and app.tabs
        assert app.selectbox(key=book_page.BOOK_KEY).value == name
        click(app, BACK)
        assert app.title[0].value == "Książki" and not app.query_params

    click(app, "a_zepsuta")
    assert app.title[0].value == r"a\_zepsuta" and "niepoprawny" in app.error[0].value
    click(app, BACK)

    app.multiselect(key=books_page.STATUS_KEY).select("partial").run()
    app.selectbox(key=books_page.SORT_KEY).select(books_page.BY_COST).run()
    click(click(app, "Świnki"), BACK)
    assert book_links(app) == ["Świnki"]
    assert app.selectbox(key=books_page.SORT_KEY).value == books_page.BY_COST


def test_book_from_the_command_opens_once(
    three_books: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _open(monkeypatch, start="b2")
    assert app.query_params["book"] == "b2" and app.tabs
    click(app, BACK)
    assert app.title[0].value == "Książki"
    # Odświeżenie listy to nowa sesja i dalej lista, nie książka z polecenia.
    assert new_session().run().title[0].value == "Książki"
