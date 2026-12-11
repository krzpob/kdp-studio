"""FR-28: opublikowana książka (`kdp-studio published`), ASIN, ISBN i blokady kroków."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from PIL import Image, ImageDraw

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import load_config
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.output import LOG_FILE
from kdp_studio.pipeline.published import (
    asin_errors,
    normalize_isbn,
    parse_date,
    product_url,
)
from kdp_studio.services.errors import DataError
from kdp_studio.services.ideas import SaveIdeasRequest, save_ideas
from kdp_studio.services.published import (
    PublishedRequest,
    UnpublishRequest,
    mark_published,
    unmark_published,
)
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

ARG = str(BOOK_DIR)
ASIN = "B0TEST0001"


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> Path:
    """Gotowa książka z okładką bez koloru (bez API)."""
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*BASE, "--pages", "12"]) == ExitCode.OK  # 26 stron: jest interior.pdf
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.OK
    capsys.readouterr()
    return BOOK_DIR


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _ideas() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "ideas.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _events(event: str) -> list[dict[str, Any]]:
    lines = (BOOK_DIR / LOG_FILE).read_text(encoding="utf-8").splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == event]


def _publish(*args: str) -> int:
    return main(["published", ARG, "--asin", ASIN, *args])


def _retitle(title: str) -> None:
    data = _ideas()
    data["book"]["title"] = title
    (BOOK_DIR / "ideas.json").write_text(json.dumps(data), encoding="utf-8")


# --- Postać ASIN i ISBN ----------------------------------------------------------------------


def test_asin_is_ten_uppercase_letters_and_digits() -> None:
    assert asin_errors("B0ABCDEFGH") == []
    assert asin_errors("1234567890") == []  # ISBN-10 książki
    assert asin_errors("B0ABCDEFG")
    assert asin_errors("b0abcdefgh")
    assert asin_errors("B0ABCDEFG-")


@pytest.mark.parametrize(
    ("value", "isbn13"),
    [
        ("978-0-306-40615-7", "9780306406157"),
        ("9780306406157", "9780306406157"),
        ("0-306-40615-2", "9780306406157"),  # ISBN-10 zamieniony na ISBN-13
        ("080442957X", "9780804429573"),
        ("979 8 88888 888 9", "9798888888889"),
    ],
)
def test_isbn_is_stored_as_isbn13_without_hyphens(value: str, isbn13: str) -> None:
    assert normalize_isbn(value) == isbn13


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("978-0-306-40615-8", "cyfra kontrolna ISBN-13"),
        ("0-306-40615-3", "cyfra kontrolna ISBN-10"),
        ("1230306406157", "978 albo 979"),
        ("12345", "ISBN-13 albo ISBN-10"),
    ],
)
def test_bad_isbn_is_refused(value: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        normalize_isbn(value)


def test_date_and_product_url() -> None:
    assert parse_date("2026-12-01") == date(2026, 12, 1)
    with pytest.raises(ValueError, match="RRRR-MM-DD"):
        parse_date("01.12.2026")
    assert product_url("amazon.de", ASIN) == f"https://amazon.de/dp/{ASIN}"


# --- Polecenie i usługa ---------------------------------------------------------------------


def test_published_records_the_entry(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _publish("--isbn", "0-306-40615-2", "--date", "2026-12-01") == ExitCode.OK
    out = capsys.readouterr().out
    assert f"Strona produktu: https://amazon.com/dp/{ASIN}" in out
    entry = _manifest()["published"]
    ideas = _ideas()["book"]
    assert entry["asin"] == ASIN and entry["isbn"] == "9780306406157"
    assert entry["market"] == "US" and entry["date"] == "2026-12-01"
    assert (entry["title"], entry["subtitle"]) == (ideas["title"], ideas["subtitle"])
    assert entry["cover_sha256"] is not None
    assert entry["interior_sha256"] is not None
    assert entry["pages_in_book"] == _manifest()["layout"]["pages_in_book"]
    assert _events("published")[0]["asin"] == ASIN


def test_published_correction_keeps_what_is_not_given(book: Path) -> None:
    assert _publish("--date", "2026-12-01") == ExitCode.OK
    _retitle("A New Title")  # tytuł w KDP jest zablokowany: poprawka go nie bierze
    assert _publish("--isbn", "9780306406157") == ExitCode.OK
    entry = _manifest()["published"]
    assert entry["isbn"] == "9780306406157" and entry["date"] == "2026-12-01"
    assert entry["title"] != "A New Title"
    assert _events("published")[-1]["corrected"] is True


def test_published_without_date_is_today(book: Path) -> None:
    assert _publish() == ExitCode.OK
    assert _manifest()["published"]["date"] == date.today().isoformat()


def test_published_reports_every_bad_field(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["published", ARG, "--asin", "zly", "--isbn", "123", "--date", "jutro"])
    assert code == ExitCode.VALIDATION_ERROR
    err = capsys.readouterr().err
    assert "--asin" in err and "--isbn" in err and "--date" in err
    assert _manifest().get("published") is None


def test_published_needs_asin_or_remove(book: Path) -> None:
    assert main(["published", ARG]) == ExitCode.VALIDATION_ERROR
    assert main(["published", ARG, "--remove", "--asin", ASIN]) == ExitCode.VALIDATION_ERROR


def test_published_remove(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _publish() == ExitCode.OK
    assert main(["published", ARG, "--remove"]) == ExitCode.OK
    assert _manifest().get("published") is None
    assert _events("unpublished")[0]["asin"] == ASIN
    capsys.readouterr()
    assert main(["published", ARG, "--remove"]) == ExitCode.OK
    assert "nie była oznaczona" in capsys.readouterr().out


def test_service_accepts_lowercase_asin(book: Path) -> None:
    progress = RecordedProgress()
    request = PublishedRequest(book=book, asin=" b0test0001 ")
    result = mark_published(load_config(), request, progress)
    assert result.info.asin == ASIN and not result.corrected
    assert result.url == f"https://amazon.com/dp/{ASIN}"
    assert unmark_published(load_config(), UnpublishRequest(book=book), progress)


def test_service_refuses_a_missing_book(tmp_path: Path) -> None:
    with pytest.raises(DataError):
        mark_published(
            load_config(), PublishedRequest(book=tmp_path / "nie", asin=ASIN), RecordedProgress()
        )


# --- Blokady -----------------------------------------------------------------------------------


def test_cover_needs_force(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _publish() == ExitCode.OK
    created = _manifest()["cover"]["created_at"]
    args = ["cover", ARG, "--no-color", "--no-select-pages"]
    assert main(args) == ExitCode.VALIDATION_ERROR
    assert "--force" in capsys.readouterr().err
    assert main([*args, "--plan"]) == ExitCode.VALIDATION_ERROR  # plan też
    assert _manifest()["cover"]["created_at"] == created
    assert main([*args, "--force"]) == ExitCode.OK
    assert "wgraj cover/cover.pdf do KDP" in capsys.readouterr().err


def test_cover_force_keeps_the_published_title(
    book: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _publish() == ExitCode.OK
    _retitle("A New Title")
    code = main(["cover", ARG, "--no-color", "--no-select-pages", "--force"])
    assert code == ExitCode.VALIDATION_ERROR
    assert "tego nie omija" in capsys.readouterr().err


def test_cover_force_keeps_the_page_count(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _publish() == ExitCode.OK
    assert main(["finalize", ARG, "--double-sided", "--force"]) == ExitCode.OK
    capsys.readouterr()
    code = main(["cover", ARG, "--no-color", "--no-select-pages", "--force"])
    assert code == ExitCode.VALIDATION_ERROR
    assert "grzbiet okładki" in capsys.readouterr().err


def test_finalize_sides_need_force(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _publish() == ExitCode.OK
    assert main(["finalize", ARG, "--double-sided"]) == ExitCode.VALIDATION_ERROR
    assert "--force" in capsys.readouterr().err
    assert _manifest()["input"]["single_sided"] is True
    assert main(["finalize", ARG]) == ExitCode.OK  # bez zmiany trybu działa
    assert main(["finalize", ARG, "--double-sided", "--force"]) == ExitCode.OK
    assert _manifest()["input"]["single_sided"] is False
    assert "kdp-studio cover --force" in capsys.readouterr().err


def test_every_step_warns_about_a_changed_title(
    book: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _publish() == ExitCode.OK
    _retitle("A New Title")
    capsys.readouterr()
    assert main(["finalize", ARG]) == ExitCode.OK
    assert "różni się od opublikowanego" in capsys.readouterr().err
    assert main(["images", ARG]) == ExitCode.OK
    assert "różni się od opublikowanego" in capsys.readouterr().err


def test_interior_reminder_after_finalize(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert (book / "interior.pdf").is_file()
    assert _publish() == ExitCode.OK
    assert main(["finalize", ARG]) == ExitCode.OK
    assert "interior.pdf różni się" not in capsys.readouterr().err
    raw = book / "raw" / "page_02.png"
    with Image.open(raw) as image:  # własna poprawka surowej grafiki: inna strona w PDF
        edited = image.convert("L")
    ImageDraw.Draw(edited).rectangle((10, 10, 40, 40), fill=0)
    edited.save(raw)
    assert main(["finalize", ARG]) == ExitCode.OK
    assert "interior.pdf różni się od wgranego" in capsys.readouterr().err


def test_redo_pages_reminds_about_the_interior(
    book: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _publish() == ExitCode.OK
    capsys.readouterr()
    assert main(["images", ARG, "--redo", "2"]) == ExitCode.OK
    assert "wgraj nowe wnętrze do KDP" in capsys.readouterr().err


def _save(book: Path, data: dict[str, Any]) -> None:
    save_ideas(load_config(), SaveIdeasRequest(book=book, ideas=data), RecordedProgress())


def test_saving_metadata_keeps_the_published_title(book: Path) -> None:
    assert _publish() == ExitCode.OK
    data = _ideas()
    data["book"]["title"] = "A New Title"
    with pytest.raises(DataError, match="tytuł"):
        _save(book, data)
    data = _ideas()
    data["book"]["subtitle"] = "For Grown-Ups"
    with pytest.raises(DataError, match="podtytuł"):
        _save(book, data)
    data = _ideas()
    data["book"]["keywords"] = [*data["book"]["keywords"][:6], "dino coloring fun"]
    _save(book, data)  # słowa kluczowe i opis można zmieniać


def test_saving_metadata_restores_the_published_title(book: Path) -> None:
    assert _publish() == ExitCode.OK
    published_title = _ideas()["book"]["title"]
    _retitle("A New Title")
    data = _ideas()
    data["book"]["title"] = published_title
    _save(book, data)
    assert _ideas()["book"]["title"] == published_title
