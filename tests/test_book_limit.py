"""#128 (FR-10, FR-20, D11): limit kosztu należy do książki. Podany przy zakładaniu (albo
`max_cost_usd` z settings.yaml) obowiązuje każdy następny krok, a limit podany przy kroku
istniejącej książki zostaje jej nowym limitem."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import load_config
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.manifest import ManifestWriter
from kdp_studio.pipeline.output import LOG_FILE
from kdp_studio.providers.fake import FakeTextProvider
from kdp_studio.services.errors import BookBusyError, DataError
from kdp_studio.services.providers import book_limit, set_book_limit
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_aplus import GOOD
from tests.test_cli import BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)
from tests.test_plan import GENERATE, _no_api, _plan

ARG = str(BOOK_DIR)
LIMIT = 7.0


@pytest.fixture
def book(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Path:
    """Gotowa książka z limitem innym niż w settings.yaml."""
    assert load_config().settings.max_cost_usd != LIMIT
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*GENERATE, "--pages", "10", "--max-cost", str(LIMIT)]) == ExitCode.OK
    capsys.readouterr()
    return BOOK_DIR


def _input() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return dict(data["input"])


def _edit_input(**changes: Any) -> None:
    writer = ManifestWriter.load(BOOK_DIR)
    for key, value in changes.items():
        setattr(writer.manifest.input, key, value)
    writer.save()


def _cover_limit(limit: float) -> None:
    writer = ManifestWriter.load(BOOK_DIR)
    cover = writer.manifest.input.cover
    assert cover is not None
    cover.max_cost = limit
    writer.save()


def _events(event: str) -> list[dict[str, Any]]:
    lines = (BOOK_DIR / LOG_FILE).read_text(encoding="utf-8").splitlines()
    return [e for e in map(json.loads, lines) if e.get("event") == event]


def test_new_book_saves_only_the_book_limit(book: Path) -> None:
    inp = _input()
    assert inp["max_cost"] == LIMIT and inp["section_limits"]
    assert all(inp[name]["max_cost"] is None for name in ("front_matter", "belongs_to", "cover"))


def test_every_step_plan_takes_the_limit_from_the_book(
    book: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    fake_text_provider: FakeTextProvider,  # noqa: F811
) -> None:
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.OK
    fake_text_provider.routes["_AplusTexts"] = GOOD
    _no_api(monkeypatch)
    idea = ManifestWriter.load(book).manifest.pages[0].idea_id
    for args in (
        ["images", ARG, "--redo", "2"],
        ["ideas", ARG, "--redo", idea],
        ["belongs-to", ARG],
        ["front-matter", ARG],
        ["cover", ARG],
        ["aplus", ARG],
    ):
        assert _plan(capsys, *args)["limit_usd"] == LIMIT, args


def test_keywords_stop_at_the_book_limit(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    writer = ManifestWriter.load(book)
    writer.manifest.cost_usd = LIMIT
    writer.save()
    assert main(["keywords", ARG]) == ExitCode.BUDGET_EXCEEDED
    err = capsys.readouterr().err
    assert "jej limit kosztu to $7.00" in err and "--max-cost" in err and "Limit kosztu" in err


def test_a_limit_given_to_a_step_becomes_the_book_limit(
    book: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert main(["images", ARG, "--max-cost", "9"]) == ExitCode.OK  # nic do zrobienia
    assert "Nowy limit książki: $7.00 → $9.00." in capsys.readouterr().out
    assert _input()["max_cost"] == 9
    [event] = _events("cost_limit_changed")
    assert (event["key"], event["old"], event["new"]) == ("max_cost", LIMIT, 9)
    _no_api(monkeypatch)
    assert _plan(capsys, "images", ARG, "--redo", "2")["limit_usd"] == 9
    assert _plan(capsys, "cover", ARG, "--max-cost", "12")["limit_usd"] == 12  # plan bez zapisu
    assert _input()["max_cost"] == 9


def test_the_same_limit_changes_nothing(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["images", ARG, "--max-cost", str(LIMIT)]) == ExitCode.OK
    assert "Nowy limit" not in capsys.readouterr().out
    assert _events("cost_limit_changed") == []


def test_section_limit_only_when_given(book: Path) -> None:
    config = load_config()
    _cover_limit(9.0)
    manifest = ManifestWriter.load(book).manifest
    assert book_limit(config, manifest, section="cover") == 9
    assert book_limit(config, manifest, section="aplus") == LIMIT
    assert book_limit(config, manifest) == LIMIT
    assert book_limit(config, manifest, 3.0, "cover") == 3
    # Stara książka: w sekcji kopia max_cost_usd z settings.yaml, krok idzie za limitem książki.
    _edit_input(section_limits=False)
    manifest = ManifestWriter.load(book).manifest
    assert book_limit(config, manifest, section="cover") == LIMIT


def test_a_step_limit_replaces_the_section_limit(
    book: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _cover_limit(9.0)
    assert main(["cover", ARG, "--no-color", "--no-select-pages", "--max-cost", "11"]) == (
        ExitCode.OK
    )
    assert "Nowy limit kroku (cover.max_cost): $9.00 → $11.00." in capsys.readouterr().out
    inp = _input()
    assert (inp["cover"]["max_cost"], inp["max_cost"]) == (11, LIMIT)


def test_old_book_follows_settings_without_saving(
    book: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _edit_input(max_cost=None)
    _no_api(monkeypatch)
    limit = _plan(capsys, "images", ARG, "--redo", "2")["limit_usd"]
    assert limit == load_config().settings.max_cost_usd
    assert _input()["max_cost"] is None


def test_set_book_limit(book: Path) -> None:
    config = load_config()
    progress = RecordedProgress()
    assert set_book_limit(config, book, 8.5, progress)
    assert progress.infos == ["Nowy limit książki: $7.00 → $8.50."]
    assert not set_book_limit(config, book, 8.5, progress)
    with pytest.raises(DataError):
        set_book_limit(config, book, 0, progress)
    lock = BookLock(book)
    lock.acquire()
    try:
        with pytest.raises(BookBusyError):
            set_book_limit(config, book, 10, progress)
    finally:
        lock.release()
    assert _input()["max_cost"] == 8.5
