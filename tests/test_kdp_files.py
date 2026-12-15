"""FR-25, #156: gotowe pliki do wgrania w KDP (`services/state.kdp_files()`), bez Streamlit."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.manifest import MANIFEST_FILE, Manifest
from kdp_studio.services.state import KdpFiles, download_name, kdp_files
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

PAGES = 12  # z 2 stronami wstępnymi 26 stron, więc powstaje interior.pdf


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    assert main(["cover", str(BOOK_DIR), "--no-color", "--no-select-pages"]) == ExitCode.OK
    return BOOK_DIR


def _files(book: Path, running: bool = False) -> KdpFiles:
    manifest = Manifest.model_validate_json((book / MANIFEST_FILE).read_text(encoding="utf-8"))
    return kdp_files(book, manifest, running=running)


def _edit(book: Path, change: Callable[[dict[str, Any]], None]) -> None:
    path = book / MANIFEST_FILE
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_ready_book(book: Path) -> None:
    files = _files(book)
    assert files.interior.path == book / "interior.pdf"
    assert files.cover.path == book / "cover" / "cover.pdf"
    assert files.interior.file_name == f"{book.name}_interior.pdf"
    assert files.cover.file_name == f"{book.name}_cover.pdf"
    for file in (files.interior, files.cover):
        assert file.blocked is None and file.warnings == []


def test_download_name_has_only_safe_characters() -> None:
    assert download_name(Path("out/Kotki w kuchni:ż"), "cover.pdf") == "Kotki_w_kuchni___cover.pdf"
    assert download_name(Path(".."), "interior.pdf") == "ksiazka_interior.pdf"


def test_both_blocked_during_a_step(book: Path) -> None:
    for files in (_files(book, running=True), _locked(book)):
        assert files.interior.path is None and files.cover.path is None
        assert files.interior.blocked is not None and "trwa krok" in files.interior.blocked
        assert files.cover.blocked == files.interior.blocked


def _locked(book: Path) -> KdpFiles:
    with BookLock(book):  # inne uruchomienie KDP Studio
        return _files(book)


def test_interior_missing_or_changed(book: Path) -> None:
    pdf = book / "interior.pdf"
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    assert _files(book).interior.blocked == (
        "interior.pdf różni się od zapisanego przy składaniu (zmieniony albo uszkodzony): "
        "złóż książkę ponownie"
    )
    pdf.unlink()
    assert _files(book).interior.blocked == "brak pliku interior.pdf: złóż książkę ponownie"
    _edit(book, lambda data: data.update(interior=None))
    assert _files(book).interior.blocked == "brak interior.pdf: złóż książkę"
    _edit(book, lambda data: data["input"].update(copyright_owner=None))
    blocked = _files(book).interior.blocked
    assert blocked is not None and "sprzed FR-23" in blocked


def test_interior_warns_about_pages_changed_after_finalize(book: Path) -> None:
    _edit(book, lambda data: data["pages"][0].update(status="raw_ok"))
    interior = _files(book).interior
    assert interior.path is not None
    assert interior.warnings == [
        "strony zmieniły się po złożeniu książki: złóż ją ponownie, zanim wgrasz "
        "interior.pdf do KDP"
    ]


def test_cover_for_another_page_count(book: Path) -> None:
    _edit(book, lambda data: data["interior"].update(pages=data["interior"]["pages"] + 4))
    pages = _manifest(book)["cover"]["geometry"]["pages_in_book"]
    assert _files(book).cover.blocked == (
        f"okładka jest dla {pages} stron, książka ma {pages + 4}: zrób okładkę od nowa"
    )


def test_cover_states(book: Path) -> None:
    _edit(book, lambda data: data["cover"].update(status="qa_failed"))
    cover = _files(book).cover
    assert cover.path is not None
    assert cover.warnings == ["okładka nie przeszła QA: obejrzyj ją przed wgraniem do KDP"]
    _edit(book, lambda data: data["cover"].update(status="failed"))
    assert _files(book).cover.blocked == "okładka nie powstała: zrób ją od nowa"
    _edit(book, lambda data: data["cover"].update(status="ok"))
    (book / "cover" / "cover.pdf").unlink()
    assert _files(book).cover.blocked == "brak pliku cover.pdf: zrób okładkę od nowa"
    _edit(book, lambda data: data.update(cover=None))
    assert _files(book).cover.blocked == "brak okładki: zrób okładkę"


def test_published_book_warns_about_other_files(book: Path) -> None:
    assert main(["published", str(BOOK_DIR), "--asin", "B0TEST0001"]) == ExitCode.OK
    assert _files(book).interior.warnings == [] and _files(book).cover.warnings == []
    _edit(
        book,
        lambda data: data["published"].update(interior_sha256="0" * 64, cover_sha256="1" * 64),
    )
    files = _files(book)
    assert files.interior.path is not None and files.cover.path is not None
    assert files.interior.warnings == [
        "interior.pdf różni się od wgranego do KDP przy publikacji (ASIN B0TEST0001): "
        "to nie jest opublikowana wersja"
    ]
    assert files.cover.warnings == [
        "cover.pdf różni się od wgranego do KDP przy publikacji (ASIN B0TEST0001): "
        "to nie jest opublikowana wersja"
    ]


def _manifest(book: Path) -> dict[str, Any]:
    data = json.loads((book / MANIFEST_FILE).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data
