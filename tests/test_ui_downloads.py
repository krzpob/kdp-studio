"""FR-25, #156: przyciski „Pobierz wnętrze (PDF)” i „Pobierz okładkę (PDF)” w `AppTest`.

Kiedy plik jest gotowy, sprawdza `tests/test_kdp_files.py`; tu: gdzie są przyciski, kiedy są
nieaktywne i czy strona mówi dlaczego. Wymaga dodatku `ui` (w CI osobne zadanie).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import LOCK_FILE
from tests.test_cli import BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import DownloadButton

from kdp_studio.ui import book_page, wizard
from kdp_studio.ui.downloads import download_key
from tests.test_ui_cover_aplus import (  # noqa: F401  (fikstury)
    Open,
    book,
    naive_cmyk,
    open_tab,
)
from tests.ui_app import texts

HEADER = (download_key("", "interior"), download_key("", "cover"))
WIZARD = (
    download_key(wizard.DOWNLOAD_PREFIX, "interior"),
    download_key(wizard.DOWNLOAD_PREFIX, "cover"),
)
COVER_TAB = download_key(book_page.COVER_DOWNLOAD, "cover")


@pytest.fixture
def ready(book: Path) -> Path:  # noqa: F811
    assert main(["cover", str(BOOK_DIR), "--no-color", "--no-select-pages"]) == ExitCode.OK
    return book


def _buttons(app: AppTest) -> dict[str, DownloadButton]:
    return {str(b.key): b for b in app.get("download_button") if isinstance(b, DownloadButton)}


def test_ready_book_has_three_places(ready: Path, open_tab: Open) -> None:  # noqa: F811
    app = open_tab("Okładka")
    buttons = _buttons(app)
    assert set(buttons) == {*HEADER, *WIZARD, COVER_TAB}
    assert not any(button.disabled for button in buttons.values())
    assert buttons[HEADER[0]].label == "Pobierz wnętrze (PDF)"
    assert buttons[HEADER[1]].label == "Pobierz okładkę (PDF)"
    assert app.get("download_button")[0].proto.ignore_rerun  # kliknięcie nie odświeża strony


def test_without_interior(book: Path, open_tab: Open) -> None:  # noqa: F811
    (book / "interior.pdf").unlink()
    app = open_tab("Strony")
    buttons = _buttons(app)
    assert buttons[HEADER[0]].disabled
    assert buttons[HEADER[0]].help == "brak pliku interior.pdf: złóż książkę ponownie"
    assert buttons[HEADER[1]].disabled and buttons[HEADER[1]].help == "brak okładki: zrób okładkę"
    text = texts(app)
    assert "Wnętrze: brak pliku interior.pdf: złóż książkę ponownie" in text
    assert "Okładka: brak okładki: zrób okładkę" in text


def test_changed_interior(ready: Path, open_tab: Open) -> None:  # noqa: F811
    pdf = ready / "interior.pdf"
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    button = _buttons(open_tab("Strony"))[HEADER[0]]
    assert button.disabled and "różni się od zapisanego przy składaniu" in button.help


def test_cover_for_another_page_count(ready: Path, open_tab: Open) -> None:  # noqa: F811
    path = ready / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    pages = data["cover"]["geometry"]["pages_in_book"]
    data["interior"]["pages"] = pages + 4
    path.write_text(json.dumps(data), encoding="utf-8")
    buttons = _buttons(open_tab("Okładka"))
    for key in (HEADER[1], COVER_TAB):
        assert buttons[key].disabled
        assert buttons[key].help == (
            f"okładka jest dla {pages} stron, książka ma {pages + 4}: zrób okładkę od nowa"
        )
    assert not buttons[HEADER[0]].disabled


def test_disabled_during_a_step(ready: Path, open_tab: Open) -> None:  # noqa: F811
    (ready / LOCK_FILE).write_text("12345", encoding="utf-8")  # krok innego uruchomienia
    buttons = _buttons(open_tab("Okładka"))
    assert set(buttons) == {*HEADER, *WIZARD, COVER_TAB}
    for button in buttons.values():
        assert button.disabled and "trwa krok" in button.help


def test_qa_failed_cover_has_a_warning(ready: Path, open_tab: Open) -> None:  # noqa: F811
    path = ready / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["cover"]["status"] = "qa_failed"
    path.write_text(json.dumps(data), encoding="utf-8")
    app = open_tab("Strony")
    assert not _buttons(app)[HEADER[1]].disabled
    assert "Okładka: okładka nie przeszła QA: obejrzyj ją przed wgraniem do KDP" in texts(app)
