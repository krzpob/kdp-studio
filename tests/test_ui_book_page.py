"""FR-25, UI-2: strona książki w `AppTest`. Wymaga dodatku `ui` (w CI osobne zadanie)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, get_args

import pytest

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.manifest import BookStatus, PageStatus
from kdp_studio.providers.fake import FakeTextProvider
from tests.test_aplus import GOOD
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import aplus_tab, book_page, labels
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

PAGES = 5
NAME = BOOK_DIR.name
Open = Callable[..., AppTest]


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR


@pytest.fixture
def open_page(monkeypatch: pytest.MonkeyPatch) -> Open:
    """Otwiera `/ksiazka?book=…` jak przeglądarka; `start` to `kdp-studio ui <książka>`."""

    def run(asked: str | None = NAME, tab: str | None = None, start: str | None = None) -> AppTest:
        app = go_to(start_ui(monkeypatch, start), BOOK_URL)
        if asked is not None:
            app.query_params["book"] = asked
        if tab is not None:
            app.session_state[book_page.TABS_KEY] = tab
        app.run()
        assert not app.exception
        return app

    return run


def _edit(path: Path, change: Callable[[dict[str, Any]], None]) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_every_status_has_a_label() -> None:
    assert set(labels.BOOK_STATUS) == set(get_args(BookStatus))
    assert set(labels.PAGE_STATUS) == set(get_args(PageStatus))


def test_plain_has_no_markdown() -> None:
    assert labels.plain("Cena $5: *a_b*") == r"Cena \$5\: \*a\_b\*"
    assert labels.plain("Żółć, 8.5 × 11") == r"Żółć\, 8\.5 × 11"


# --- Wybór książki ---------------------------------------------------------------------------


def test_choice_changes_the_address(book: Path, open_page: Open) -> None:
    app = open_page(asked=None)
    assert "Wybierz książkę z listy" in texts(app) and not app.title
    choice = app.selectbox(key=book_page.BOOK_KEY)
    assert choice.options == [NAME]

    choice.select(NAME).run()
    assert app.query_params["book"] == NAME and app.title

    app.selectbox(key=book_page.BOOK_KEY).set_value(None).run()
    assert "book" not in app.query_params and not app.title


def test_address_beats_the_book_from_the_command(book: Path, open_page: Open) -> None:
    app = open_page(asked="inna", start=NAME)
    assert "nie ma książki „inna”" in texts(app) and not app.title


@pytest.mark.parametrize("asked", [f"../output/{NAME}", ".", "", str(BOOK_DIR.resolve())])
def test_only_books_from_the_list_open(asked: str, book: Path, open_page: Open) -> None:
    app = open_page(asked=asked)
    assert not app.title and app.error


def test_empty_output_dir(open_page: Open) -> None:
    assert "nie ma książek" in texts(open_page(asked=None))


def test_broken_manifest_is_an_error_on_the_page(book: Path, open_page: Open) -> None:
    (book / "manifest.json").write_text("{}", encoding="utf-8")
    app = open_page()
    assert "niepoprawny" in app.error[0].value and not app.tabs


# --- Zawartość -------------------------------------------------------------------------------


def test_gallery_follows_manifest_and_files(book: Path, open_page: Open) -> None:
    (book / "page_02.png").unlink()  # zostaje surowa grafika
    (book / "page_03.png").write_bytes(b"to nie jest PNG")
    (book / "page_04.png").unlink()
    (book / "raw" / "page_04.png").unlink()

    def change(data: dict[str, Any]) -> None:
        first, _, _, fourth, fifth = data["pages"]
        first["attempts"] = 3
        first["qa"] = {"pass": False, "issues": [{"criterion": "text", "detail": "napis"}]}
        fourth.update(status="failed", error="moderation_blocked")
        fifth.update(action="regenerate", edited_by_user=True, idea_id="idea_99")

    _edit(book / "manifest.json", change)
    ideas = json.loads((book / "ideas.json").read_text(encoding="utf-8"))

    app = open_page()
    text = texts(app)

    assert app.title[0].value.replace("\\", "") == ideas["book"]["title"]
    assert {m.label: m.value for m in app.metric}["Gotowe strony"] == f"{PAGES - 1} / {PAGES}"
    assert len(app.image) == PAGES - 2  # bez uszkodzonej i bez brakującej
    assert "nie można odczytać page_03.png" in text
    assert "brak pliku page_02.png" in text and "brak pliku page_01.png" not in text
    assert ideas["pages"][0]["scene"] in text
    assert "3 próby · QA: odrzucona (text: napis)" in text
    assert "idea_99 (nie ma go w ideas.json)" in text
    assert "do ponownego wygenerowania" in text and "podmieniona ręcznie" in text
    assert "- page_04: moderation_blocked" in text  # zbiorcze ostrzeżenia


def test_book_without_images(open_page: Open) -> None:
    assert main(["ideas", *BASE[1:], "--pages", str(PAGES)]) == ExitCode.OK
    app = open_page()
    assert not app.image and texts(app).count("brak grafiki") == PAGES


def test_broken_ideas_do_not_hide_pages(book: Path, open_page: Open) -> None:
    (book / "ideas.json").write_text("{", encoding="utf-8")
    app = open_page()
    assert "ideas.json" in app.error[0].value.replace("\\", "")
    assert app.title[0].value == "Dinozaury" and len(app.image) == PAGES
    open_page(tab="Metadane i opis")


def test_busy_book(book: Path, open_page: Open) -> None:
    assert "pracuje teraz" not in texts(open_page())
    with BookLock(book):
        assert "pracuje teraz" in texts(open_page())


def test_metadata_and_description(book: Path, open_page: Open) -> None:
    ideas = json.loads((book / "ideas.json").read_text(encoding="utf-8"))["book"]
    description = (book / "description.html").read_text(encoding="utf-8").strip()

    app = open_page(tab="Metadane i opis")
    assert [c.value for c in app.code] == [
        ideas["title"],
        ideas["subtitle"],
        *ideas["keywords"],
        description,
    ]
    assert f"{len(description)} / 4000 znaków" in texts(app)

    (book / "description.html").unlink()
    app = open_page(tab="Metadane i opis")
    assert app.code[-1].value == ideas["description"]
    assert f"Opis ({len(ideas['description'])} znaków" in texts(app)


def test_canva_and_log(book: Path, open_page: Open) -> None:
    title = (book / "canva.md").read_text(encoding="utf-8").splitlines()[0]
    assert title in texts(open_page(tab="Canva"))

    table = open_page(tab="Log").dataframe[0].value
    assert list(table.columns) == ["Czas", "Poziom", "Zdarzenie", "Szczegóły"]
    assert table["Zdarzenie"][0] == "run_end"  # od najnowszego


@pytest.mark.parametrize(
    ("tab", "message"),
    [
        ("Strony wstępne", "nie ma jeszcze stron wstępnych"),
        ("Okładka", "kdp-studio cover"),
        ("A+ Content", "kdp-studio aplus"),
        ("Canva", "przy składaniu książki"),
        ("Log", "Log książki jest pusty"),
    ],
)
def test_parts_not_made_yet(tab: str, message: str, book: Path, open_page: Open) -> None:
    _edit(book / "manifest.json", lambda data: data.update(front_matter={}))
    for name in ("canva.md", "kdp-studio.log"):
        (book / name).unlink()
    assert message in texts(open_page(tab=tab))


def test_front_pages_cover_and_aplus(
    open_page: Open,
    fake_text_provider: FakeTextProvider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_text_provider.routes["_AplusTexts"] = GOOD
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    book = str(BOOK_DIR)
    assert main([*BASE, "--pages", "10"]) == ExitCode.OK
    assert main(["cover", book, "--no-color", "--no-select-pages"]) == ExitCode.OK
    assert main(["aplus", book]) == ExitCode.OK
    _edit(
        BOOK_DIR / "manifest.json", lambda data: data["cover"].update(warnings=["zmiana kolorów"])
    )

    app = open_page(tab="Strony wstępne")
    text = texts(app)
    assert "okładka: zmiana kolorów" in text
    assert "front_copyright" in text
    assert len(app.image) == text.count("**front_")

    app = open_page(tab="Okładka")  # UI-7a: miniaturka 160 px i 2×, potem cztery podglądy
    assert len(app.image) == 6
    assert "Tak okładka wygląda w wynikach wyszukiwania Amazona." in texts(app)
    width = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))["cover"][
        "title_width"
    ]
    assert f"Tytuł zajmuje {width:.0%} szerokości przodu." in texts(app)
    (BOOK_DIR / "cover" / "cover_proof.png").unlink()
    app = open_page(tab="Okładka")
    assert len(app.image) == 5 and "brak pliku cover/cover_proof.png" in texts(app)

    app = open_page(tab="A+ Content")
    page = app.get("iframe")[0].proto.srcdoc  # UI-7: najpierw moduły jak na stronie produktu
    assert "<section>" in page and 'class="desktop"' in page
    assert 'src="data:image/jpeg;base64,' in page and 'src="aplus/' not in page
    app.segmented_control(key=aplus_tab.VIEW_KEY).set_value(aplus_tab.COPY).run()
    page = app.get("iframe")[0].proto.srcdoc
    assert page.count('data-copy="') >= 10
    assert 'src="data:image/jpeg;base64,' in page and 'src="aplus/' not in page
