"""FR-32: dodawanie stron do gotowej książki (`kdp-studio pages`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import LOCK_FILE
from kdp_studio.pipeline.ideas import ADD_SCENES_RULES, SCENES_RULES
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider
from tests.conftest import more_ideas, more_ideas_response
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)

IDEAS = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
BOOK = Path("output/dinozaury_przedszkole_kawaii_letter")
ARG = str(BOOK)


@pytest.fixture
def images(monkeypatch: pytest.MonkeyPatch) -> FakeImageProvider:
    provider = FakeImageProvider()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: provider)
    return provider


@pytest.fixture(autouse=True)
def more(fake_text_provider: FakeTextProvider) -> FakeTextProvider:  # noqa: F811
    fake_text_provider.routes["_LLMMoreIdeas"] = more_ideas_response
    return fake_text_provider


def _json(name: str) -> dict[str, Any]:
    data = json.loads((BOOK / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _snapshot() -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in BOOK.iterdir() if p.is_file()}


def _calls(provider: FakeTextProvider) -> list[str]:
    return [c.schema.__name__ for c in provider.calls]


def _book(pages: int = 3) -> None:
    assert main([*IDEAS, "--pages", str(pages)]) == ExitCode.OK
    assert main(["images", ARG]) == ExitCode.OK
    assert main(["finalize", ARG]) == ExitCode.OK


def _add_reserve(count: int) -> None:
    """Ręcznie dopisany zapas w ideas.json (FR-17 pozwala edytować plik)."""
    ideas = _json("ideas.json")
    first = len(ideas["pages"]) + 1
    for i, idea in enumerate(more_ideas(count, 100), start=first):
        ideas["pages"].append({"id": f"idea_{i:02d}", **idea})
    (BOOK / "ideas.json").write_text(json.dumps(ideas), encoding="utf-8")


def test_reserve_idea_gets_the_new_page_and_reserve_is_topped_up(
    more: FakeTextProvider, images: FakeImageProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    _book()
    before = _json("manifest.json")
    assert [p["idea_id"] for p in before["pages"]] == ["idea_01", "idea_02", "idea_03"]
    (BOOK / "interior.pdf").write_bytes(b"%PDF stary")  # wnętrze dla 3 stron
    more.calls.clear()
    assert main(["pages", ARG, "--add", "1"]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "Pomysły z zapasu na nowe strony: idea_04" in out
    # Zapas 4 stron to 1 pomysł, a jedyny poszedł na stronę: jedno wywołanie go uzupełnia.
    assert _calls(more) == ["_LLMMoreIdeas", "_Review"]
    manifest = _json("manifest.json")
    assert manifest["input"]["pages"] == 4
    assert manifest["status"] == "partial"
    assert manifest["layout"]["pages_in_book"] == before["layout"]["pages_in_book"] + 2
    assert manifest["pages"][:3] == before["pages"]
    page = manifest["pages"][3]
    assert (page["page"], page["name"], page["idea_id"], page["status"]) == (
        4,
        "page_04",
        "idea_04",
        "pending",
    )
    assert page["prompt"].startswith("Scene: A friendly dinosaur number 4")
    ideas = _json("ideas.json")
    assert [i["id"] for i in ideas["pages"]] == [
        "idea_01",
        "idea_02",
        "idea_03",
        "idea_04",
        "idea_05",
    ]
    assert manifest["ideas"]["count"] == 5 and manifest["ideas"]["reserve"] == 1
    prompts = _json("prompts.json")
    assert [p["idea_id"] for p in prompts["pages"]] == [i["id"] for i in ideas["pages"]]
    assert not (BOOK / "interior.pdf").exists()
    events = [
        json.loads(line)
        for line in (BOOK / "kdp-studio.log").read_text(encoding="utf-8").splitlines()
    ]
    added = [e for e in events if e["event"] == "pages_added"]
    assert added[0]["before"] == 3 and added[0]["after"] == 4

    # Grafiki robi zwykły krok images: tylko nowa strona, stare zostają.
    images.requests.clear()
    assert main(["images", ARG]) == ExitCode.OK
    assert [r.prompt for r in images.requests] == [page["prompt"]]
    assert main(["finalize", ARG]) == ExitCode.OK
    assert _json("manifest.json")["status"] == "completed"
    assert (BOOK / "page_04.png").is_file()


def test_reserve_big_enough_makes_no_api_call(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    _add_reserve(3)

    def no_text(name: str, model: str) -> FakeTextProvider:
        raise AssertionError("zapas wystarcza: bez modelu tekstowego")

    monkeypatch.setattr(cli, "create_text_provider", no_text)
    assert main(["pages", ARG, "--add", "2", "--plan"]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "Pomysły z zapasu, bez kosztu: idea_04, idea_05." in out
    assert "Bez wywołań API: krok nic nie kosztuje." in out
    assert main(["pages", ARG, "--add", "2"]) == ExitCode.OK
    assert "bez kosztu" in capsys.readouterr().out
    manifest = _json("manifest.json")
    assert [p["idea_id"] for p in manifest["pages"]] == [f"idea_0{i}" for i in range(1, 6)]
    assert manifest["status"] == "ideas_ready"  # przed pierwszą grafiką jak po kroku 1


def test_missing_ideas_come_from_the_model_with_new_ids(more: FakeTextProvider) -> None:
    _book()
    more.calls.clear()
    assert main(["pages", ARG, "--pages", "6"]) == ExitCode.OK
    # 1 pomysł z zapasu, 2 od modelu na strony i 2 do zapasu (ceil(6 × 0.2)), w jednej rundzie.
    assert _calls(more) == ["_LLMMoreIdeas", "_Review"]
    assert "Return exactly 4 NEW page ideas" in more.calls[0].user
    manifest = _json("manifest.json")
    assert [p["idea_id"] for p in manifest["pages"][3:]] == ["idea_04", "idea_05", "idea_06"]
    ideas = _json("ideas.json")
    assert [i["id"] for i in ideas["pages"]] == [f"idea_0{i}" for i in range(1, 9)]
    assert ideas["pages"][4]["title"].startswith("Extra dinosaur")
    assert ideas["review"]["rounds"] >= 2


def test_plan_shows_effects_and_changes_nothing(
    more: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    _book()
    (BOOK / "interior.pdf").write_bytes(b"%PDF stary")
    before = _snapshot()
    more.calls.clear()
    capsys.readouterr()
    assert main(["pages", ARG, "--add", "2", "--plan", "--json"]) == ExitCode.OK
    plan = json.loads(capsys.readouterr().out)
    assert more.calls == []
    assert _snapshot() == before
    assert plan["step"] == "pages" and plan["api_calls"]
    assert [i["name"] for i in plan["items"]] == ["nowe pomysły"]
    notes = "\n".join(plan["notes"])
    assert "Nowe strony: page_04–page_05" in notes
    assert "Margines przy grzbiecie bez zmian" in notes
    assert "interior.pdf zostanie usunięty" in notes
    assert "Cena minimalna (US)" in notes
    assert "Grafiki nowych stron zrobi potem krok images: 2 ×" in notes


def test_margin_change_is_in_the_plan(capsys: pytest.CaptureFixture[str]) -> None:
    # 149 grafik × 2 + 2 strony wstępne = 300 stron; jeszcze jedna przekracza próg tabeli KDP
    # (301–500 stron: 0.625" przy grzbiecie, więcej niż margines bezpieczny 0.5").
    assert main([*IDEAS, "--pages", "149"]) == ExitCode.OK
    capsys.readouterr()
    assert main(["pages", ARG, "--add", "1", "--plan"]) == ExitCode.OK
    assert "Margines przy grzbiecie rośnie" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--add", "1", "--pages", "5"], "--add i --pages naraz: podaj tylko jedno"),
        ([], "podaj --add N (nowe strony) albo --pages M"),
        (["--add", "0"], "--add: podaj co najmniej 1"),
        (["--pages", "3"], "--pages: książka ma już 3 grafiki"),
        (["--pages", "100"], "--pages: przy 100 grafikach nazwy stron mają trzy cyfry"),
        (["--add", "198"], "--add: książka miałaby 201 grafik, a limit to 200"),
    ],
)
def test_bad_requests_change_nothing(
    more: FakeTextProvider, capsys: pytest.CaptureFixture[str], args: list[str], message: str
) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    before = _snapshot()
    more.calls.clear()
    assert main(["pages", ARG, *args]) == ExitCode.VALIDATION_ERROR
    assert message in capsys.readouterr().err
    assert more.calls == []
    assert _snapshot() == before


def test_published_book_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    _book()
    assert main(["published", ARG, "--asin", "B0ABCDEFGH"]) == ExitCode.OK
    before = _snapshot()
    assert main(["pages", ARG, "--add", "1", "--plan"]) == ExitCode.VALIDATION_ERROR
    assert main(["pages", ARG, "--add", "1"]) == ExitCode.VALIDATION_ERROR
    assert "książka jest opublikowana (ASIN B0ABCDEFGH)" in capsys.readouterr().err
    assert _snapshot() == before


def test_busy_book_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    (BOOK / LOCK_FILE).write_text("pid 1, x\n", encoding="utf-8")
    assert main(["pages", ARG, "--add", "1"]) == ExitCode.VALIDATION_ERROR
    assert "trwa inny krok" in capsys.readouterr().err
    assert _json("manifest.json")["input"]["pages"] == 3


def test_book_file_with_the_old_count_is_a_warning(
    images: FakeImageProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    book_file = Path("kotki.yaml")
    book_file.write_text(
        yaml.safe_dump({"theme": "Dinozaury", "age": "przedszkole", "style": "kawaii", "pages": 3}),
        encoding="utf-8",
    )
    assert main(["ideas", "--config-file", str(book_file)]) == ExitCode.OK
    assert main(["pages", ARG, "--add", "1"]) == ExitCode.OK
    capsys.readouterr()
    assert main(["images", ARG, "--config-file", str(book_file)]) == ExitCode.OK
    err = capsys.readouterr().err
    assert "kotki.yaml: pages: plik ma 3, a książka po dodaniu stron 4" in err
    assert len(images.requests) == 4
    assert _json("manifest.json")["input"]["pages_before_added"] == 3

    # Mniej niż przed dodaniem to nie jest stary plik, tylko inna książka: błąd jak dotąd.
    data = {"theme": "Dinozaury", "age": "przedszkole", "style": "kawaii", "pages": 2}
    book_file.write_text(yaml.safe_dump(data), encoding="utf-8")
    assert main(["images", ARG, "--config-file", str(book_file)]) == ExitCode.VALIDATION_ERROR


# --- FR-26: książka z własnymi scenami --------------------------------------------------------


def _scenes_file(name: str, titles: list[str]) -> Path:
    path = Path(name)
    path.write_text(
        yaml.safe_dump(
            [{"title": t, "scene": f"Lisek {t.lower()}", "elements": []} for t in titles],
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    return path


def test_own_scenes_book_takes_only_new_scenes(
    more: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    scenes = _scenes_file("sceny.yaml", ["Śnieg", "Las", "Rzeka"])
    base = ["ideas", "--theme", "Przygody liska", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*base, "--scenes", str(scenes)]) == ExitCode.OK
    book = Path("output/przygody_liska_przedszkole_kawaii_letter")
    assert main(["pages", str(book), "--add", "1"]) == ExitCode.VALIDATION_ERROR
    assert "--add: książka ma własne sceny (FR-26)" in capsys.readouterr().err

    extra = _scenes_file("nowe.yaml", ["Góry", "Łąka"])
    more.calls.clear()
    assert main(["pages", str(book), "--add-scenes", str(extra)]) == ExitCode.OK
    assert _calls(more)[0] == "_LLMMoreScenes"
    assert "Lisek góry" in more.calls[0].user and "metadata describes" not in more.calls[0].system
    manifest = json.loads((book / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["input"]["pages"] == 5
    assert [s["title"] for s in manifest["input"]["scenes"]] == [
        "Śnieg",
        "Las",
        "Rzeka",
        "Góry",
        "Łąka",
    ]
    ideas = json.loads((book / "ideas.json").read_text(encoding="utf-8"))
    by_id = {i["id"]: i for i in ideas["pages"]}
    new = [by_id[p["idea_id"]] for p in manifest["pages"][3:]]
    assert [(i["title"], i["source"], i["scene"]) for i in new] == [
        ("Góry", "user", "EN: Lisek góry"),
        ("Łąka", "user", "EN: Lisek łąka"),
    ]


def test_add_scenes_needs_an_own_scenes_book(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    extra = _scenes_file("nowe.yaml", ["Góry"])
    assert main(["pages", ARG, "--add-scenes", str(extra)]) == ExitCode.VALIDATION_ERROR
    assert "--add-scenes: książka nie ma własnych scen" in capsys.readouterr().err


def test_add_scenes_rules_have_no_metadata() -> None:
    assert "metadata describes" in SCENES_RULES
    assert "metadata describes" not in ADD_SCENES_RULES
    assert "add new pages to a finished book" in ADD_SCENES_RULES
