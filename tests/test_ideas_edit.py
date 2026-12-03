"""FR-25 UI-5 (FR-17, FR-03): zapis poprawionego ideas.json i plan `ideas --redo` w usługach.

`save_ideas()` zapisuje plik jak ręczna edycja, ale sprawdza go od razu; `redo_ideas_plan()`
liczy koszt `ideas --redo` bez wywołań API i bez zmian w książce (#90).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.book_input import BookInput
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import load_config
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.idea_review import DEFAULT_MAX_TOPUPS
from kdp_studio.pipeline.listing import DESCRIPTION_FILE
from kdp_studio.pipeline.manifest import sha256_file
from kdp_studio.pipeline.output import IDEAS_FILE, LOG_FILE
from kdp_studio.providers.fake import FakeTextProvider
from kdp_studio.services.errors import BookBusyError, DataError
from kdp_studio.services.ideas import (
    RedoIdeasRequest,
    SaveIdeasRequest,
    redo_ideas_plan,
    save_ideas,
)
from kdp_studio.services.images import ImagesRequest, images_plan
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)
from tests.test_steps import IDEAS

PAGES = 3


@pytest.fixture
def book() -> Path:
    """Gotowa książka: każda strona ma grafikę."""
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR


@pytest.fixture
def ideas_only() -> Path:
    """Książka po kroku 1: strony bez grafik."""
    assert main([*IDEAS, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR


def _data(book: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((book / IDEAS_FILE).read_text(encoding="utf-8"))
    return data


def _files(book: Path) -> dict[str, bytes]:
    """Pliki książki bez logu: odmowa zapisu trafia do kdp-studio.log (NFR-09)."""
    return {
        str(p.relative_to(book)): p.read_bytes()
        for p in book.rglob("*")
        if p.is_file() and p.name != LOG_FILE
    }


def _save(book: Path, data: dict[str, Any], **kwargs: Any) -> tuple[Any, RecordedProgress]:
    progress = RecordedProgress()
    request = SaveIdeasRequest(book=book, ideas=data, **kwargs)
    return save_ideas(load_config(), request, progress), progress


def _refused(book: Path, data: dict[str, Any]) -> list[str]:
    before = _files(book)
    with pytest.raises(DataError) as e:
        _save(book, data)
    assert _files(book) == before  # nic się nie zmieniło, także log i blokada
    return e.value.errors


# --- Zapis ---------------------------------------------------------------------------------


def test_free_fields_need_no_new_image(book: Path) -> None:
    data = _data(book)
    page = data["pages"][1]
    page.update(title="Nowy tytuł", elements=["kite"], subject="cat", characters=2)
    result, progress = _save(book, data, expected_sha256=sha256_file(book / IDEAS_FILE))
    assert result.changed == [page["id"]]
    assert not result.metadata and result.regenerate == []
    saved = _data(book)["pages"][1]
    assert (saved["title"], saved["elements"], saved["subject"]) == ("Nowy tytuł", ["kite"], "cat")
    plan = images_plan(load_config(), ImagesRequest(book=book))
    assert not plan.items  # tytuł, przedmioty i tagi nie trafiają do promptu grafiki
    assert any("Zapisano" in line for line in progress.infos)


def test_new_scene_of_a_drawn_page_is_planned_again(book: Path) -> None:
    data = _data(book)
    data["pages"][0]["scene"] = "A dinosaur flies a kite"
    result, progress = _save(book, data)
    assert result.regenerate == ["page_01"]
    assert any("page_01" in line and "płatnie" in line for line in progress.infos)
    plan = images_plan(load_config(), ImagesRequest(book=book))
    assert [(i.name, i.reason) for i in plan.items] == [("page_01", "zmieniony pomysł albo prompt")]


def test_metadata_rebuild_the_description(book: Path) -> None:
    data = _data(book)
    old_plan = data["book"]["keyword_plan"]
    data["book"].update(
        title="  Wesołe   dinozaury ",
        headline="Big <b>dinos</b> & friends",
        about="Thirty pages of fun.",
        keywords=[*data["book"]["keywords"][1:], data["book"]["keywords"][1].upper()],
    )
    result, _ = _save(book, data)
    assert result.metadata
    saved = _data(book)["book"]
    assert saved["title"] == "Wesołe dinozaury"
    assert saved["headline"] == "Big <b>dinos</b> &amp; friends"
    assert saved["description"] == "Big dinos & friends Thirty pages of fun."
    assert saved["keywords"] == data["book"]["keywords"][:-1]
    assert [k["phrase"] for k in saved["keyword_plan"]] == [k["phrase"] for k in old_plan[1:]]
    html = (book / DESCRIPTION_FILE).read_text(encoding="utf-8")
    assert html.startswith("<b>Wesołe dinozaury</b>\n<h4>Big <b>dinos</b> &amp; friends</h4>")
    manifest = json.loads((book / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["description"]["chars"] == len(html.strip())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"headline": 'Hi <a href="x">there</a>'}, "metadane: hasło: niedozwolony znacznik <a>"),
        ({"about": "  "}, "metadane: akapit opisu nie może być pusty"),
        ({"title": "T" * 150, "subtitle": "S" * 60}, "tytuł i podtytuł mają razem 210 znaków"),
        ({"keywords": [f"k{i}" for i in range(8)]}, "metadane: keywords: List should have"),
        ({"title": "Grinch coloring book"}, "chroniona nazwa: book.title: Grinch"),
    ],
)
def test_bad_metadata_changes_nothing(book: Path, change: dict[str, Any], message: str) -> None:
    data = _data(book)
    data["book"].update(change)
    assert any(message in line for line in _refused(book, data))


def test_bad_page_idea_names_the_idea(book: Path) -> None:
    data = _data(book)
    data["pages"][1]["scene"] = " "
    data["pages"][2]["cast"] = ["Feliks"]
    errors = _refused(book, data)
    assert any(line.startswith(f"{data['pages'][1]['id']}: scene: ") for line in errors)


def test_unknown_hero_and_protected_scene(ideas_only: Path) -> None:
    data = _data(ideas_only)
    data["pages"][0]["cast"] = ["Feliks"]
    assert any("nieznany bohater „Feliks”" in line for line in _refused(ideas_only, data))
    data = _data(ideas_only)
    data["pages"][0]["scene"] = "Mickey Mouse waves"
    errors = _refused(ideas_only, data)
    assert any("chroniona nazwa: idea_01: scene: Mickey Mouse" in line for line in errors)


def test_changed_file_is_not_overwritten(book: Path) -> None:
    seen = sha256_file(book / IDEAS_FILE)
    data = _data(book)
    data["pages"][0]["title"] = "Mój tytuł"
    (book / IDEAS_FILE).write_text(json.dumps(_data(book), indent=1), encoding="utf-8")
    before = _files(book)
    with pytest.raises(DataError, match="zmienił się od otwarcia strony"):
        _save(book, data, expected_sha256=seen)
    assert _files(book) == before


def test_busy_book_is_not_written(book: Path) -> None:
    data = _data(book)
    data["pages"][0]["title"] = "Mój tytuł"
    with BookLock(book), pytest.raises(BookBusyError):
        _save(book, data)
    assert _data(book)["pages"][0]["title"] != "Mój tytuł"


# --- Plan --redo ---------------------------------------------------------------------------


def test_redo_plan_costs_text_calls_and_changes_nothing(book: Path) -> None:
    before = _files(book)
    data = _data(book)
    reserve = data["pages"][PAGES]["id"]
    request = RedoIdeasRequest(book=book, ids=["idea_02", reserve])
    plan = redo_ideas_plan(load_config(), request)
    [item] = plan.items
    assert item.name == f"idea_02, {reserve}"
    [call] = item.calls
    assert call.kind == "text"
    assert (call.count, call.max_count) == (2, 2 * (1 + DEFAULT_MAX_TOPUPS))  # z weryfikacją
    assert plan.cost_usd > 0 and plan.step == "ideas"
    assert plan.notes[0].startswith("idea_02 (page_02): stara grafika zostaje")
    assert plan.notes[1] == f"{reserve}: zapasowy pomysł dla QA, bez strony."
    assert _files(book) == before


def test_redo_plan_without_review(ideas_only: Path) -> None:
    values = BookInput(review_ideas=False)
    request = RedoIdeasRequest(book=ideas_only, ids=["idea_01"], values=values)
    plan = redo_ideas_plan(load_config(), request)
    [call] = plan.items[0].calls
    assert (call.count, call.max_count) == (1, 1 + DEFAULT_MAX_TOPUPS)
    assert plan.notes == ["idea_01 (page_01): strona bez grafiki dostanie nowy pomysł."]


def test_redo_plan_refuses_unknown_and_own_scenes(ideas_only: Path) -> None:
    with pytest.raises(DataError, match="nie ma pomysłów idea_77"):
        redo_ideas_plan(load_config(), RedoIdeasRequest(book=ideas_only, ids=["idea_77"]))
    data = _data(ideas_only)
    data["pages"][0]["source"] = "user"
    (ideas_only / IDEAS_FILE).write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(DataError, match="to Twoje sceny"):
        redo_ideas_plan(load_config(), RedoIdeasRequest(book=ideas_only, ids=["idea_01"]))


def test_cli_redo_plan_as_json(
    ideas_only: Path,
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    calls = len(fake_text_provider.calls)
    capsys.readouterr()
    args = ["ideas", str(ideas_only), "--redo", "idea_02", "--no-review-ideas"]
    assert main([*args, "--plan", "--json"]) == ExitCode.OK
    plan = json.loads(capsys.readouterr().out)
    assert plan["step"] == "ideas" and plan["items"][0]["name"] == "idea_02"
    assert plan["items"][0]["calls"][0]["count"] == 1
    assert main([*args, "--plan"]) == ExitCode.OK
    assert "Plan kroku ideas" in capsys.readouterr().out
    assert len(fake_text_provider.calls) == calls


def test_cli_plan_of_a_new_book_writes_nothing(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    """FR-25 UI-6: plan kroku 1 nowej książki, bez wywołań API i bez katalogu książki."""
    capsys.readouterr()
    assert main([*IDEAS, "--plan", "--json"]) == ExitCode.OK
    plan = json.loads(capsys.readouterr().out)  # komunikaty idą na stderr, stdout to JSON
    assert plan["step"] == "ideas"
    assert [item["name"] for item in plan["items"]] == ["pomysły", "weryfikacja"]
    assert plan["book_cost_usd"] == 0
    assert main([*IDEAS, "--plan", "--no-review-ideas"]) == ExitCode.OK
    assert "weryfikacja" not in capsys.readouterr().out
    assert not fake_text_provider.calls
    assert not Path("output").exists()
