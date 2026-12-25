"""FR-25, #175: pobieranie grafik A+ (paczka ZIP i pojedyncze pliki)."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.manifest import MANIFEST_FILE, Manifest
from kdp_studio.services.state import aplus_files
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1.element_tree import DownloadButton

from kdp_studio.ui import downloads
from tests.test_ui_cover_aplus import (  # noqa: F401  (fikstury)
    Open,
    aplus_book,
    book,
    naive_cmyk,
    open_tab,
)


def _manifest(path: Path) -> Manifest:
    return Manifest.model_validate_json((path / MANIFEST_FILE).read_text(encoding="utf-8"))


def test_files_of_every_module(aplus_book: Path) -> None:  # noqa: F811
    result = aplus_files(aplus_book, _manifest(aplus_book))
    expected = [f.path for m in _manifest(aplus_book).aplus.modules for f in m.files]  # type: ignore[union-attr]
    assert [f.path for f in result.files] == [aplus_book / p for p in expected]
    assert result.archive_name == f"{aplus_book.name}_aplus.zip"
    assert result.blocked is None and result.warnings == []

    data = downloads._zipper([f.path for f in result.files if f.path is not None])()
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == [Path(p).name for p in expected]


def test_missing_image_and_running_step(aplus_book: Path) -> None:  # noqa: F811
    manifest = _manifest(aplus_book)
    first = aplus_files(aplus_book, manifest).files[0].path
    assert first is not None
    first.unlink()
    result = aplus_files(aplus_book, manifest)
    assert result.files and "brak pliku" in result.warnings[0]
    with BookLock(aplus_book):
        busy = aplus_files(aplus_book, manifest)
    assert busy.files == [] and busy.blocked is not None


def test_book_without_aplus(book: Path) -> None:  # noqa: F811
    result = aplus_files(book, _manifest(book))
    assert result.files == [] and result.blocked == "brak A+ Content: zrób A+"


def test_buttons_in_aplus_tab(aplus_book: Path, open_tab: Open) -> None:  # noqa: F811
    app = open_tab("A+ Content")
    keys = {str(b.key) for b in app.get("download_button") if isinstance(b, DownloadButton)}
    assert downloads.APLUS_ZIP_KEY in keys
    app.session_state[downloads.APLUS_SINGLE_KEY] = True
    app.run()
    assert not app.exception
    keys = {str(b.key) for b in app.get("download_button") if isinstance(b, DownloadButton)}
    for file in aplus_files(aplus_book, _manifest(aplus_book)).files:
        assert file.path is not None
        assert downloads.aplus_file_key(file.path) in keys
