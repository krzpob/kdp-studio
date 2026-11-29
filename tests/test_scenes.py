"""FR-26: własne sceny użytkownika (`--scenes`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.book_input import BookInputError, load_book_file, load_scenes
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig
from kdp_studio.models import BookSpec, UserScene
from kdp_studio.pipeline.idea_review import AUTHOR_MARK, IdeaReviewer, ReviewResult
from kdp_studio.pipeline.ideas import RESERVE_STYLE, IdeaGenerator, build_more_prompts
from kdp_studio.providers.base import ProviderError
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider
from tests.conftest import approve_all, review_response, scene_tags, user_scenes_response
from tests.test_cli import _vision, fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)

BOOK = Path("output/przygody_liska_przedszkole_kawaii_letter")
ARG = str(BOOK)
NEW = ["--theme", "Przygody liska", "--age", "przedszkole", "--style", "kawaii"]
SCENES: list[dict[str, Any]] = [
    {"title": "Poranek", "scene": "lisek Żabek budzi się w norce", "elements": ["norka"]},
    {"title": "Rzeka", "scene": "lisek płynie łódką"},
    {"title": "Noc", "scene": "lisek patrzy na gwiazdy"},
]


def _write(path: Path, data: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def _scenes_file(data: object = SCENES) -> str:
    return str(_write(Path("sceny.yaml"), data))


def _read(name: str) -> dict[str, Any]:
    data = json.loads((BOOK / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _spec(scenes: list[dict[str, Any]] = SCENES) -> BookSpec:
    return BookSpec(
        theme="Przygody liska",
        age="wczesnoszkolne",
        style="cozy",
        format="square",
        pages=len(scenes),
        front_matter_pages=2,
        scenes=tuple(UserScene.model_validate(s) for s in scenes),
    )


# --- Plik scen -----------------------------------------------------------------------------


def test_scene_errors_give_the_scene_number(tmp_path: Path) -> None:
    path = _write(
        tmp_path / "sceny.yaml",
        [SCENES[0], {"title": "Bez sceny"}, {"title": "Pusta", "scene": "  "}, "tekst"],
    )
    with pytest.raises(BookInputError) as e:
        load_scenes(path)
    assert e.value.errors == [
        "sceny.yaml: scena 2: scene: brak wymaganego pola",
        "sceny.yaml: scena 3: scene: nie może być puste",
        "sceny.yaml: scena 4: oczekiwano pól title i scene",
    ]


def test_unknown_scene_key_is_an_error(tmp_path: Path) -> None:
    path = _write(tmp_path / "sceny.yaml", [{**SCENES[0], "elemnts": ["norka"]}])
    with pytest.raises(BookInputError, match="scena 1: elemnts: nieznany klucz"):
        load_scenes(path)


@pytest.mark.parametrize(
    ("data", "message"), [([], "lista scen jest pusta"), ({"title": "x"}, "oczekiwano listy scen")]
)
def test_file_must_be_a_list_with_scenes(tmp_path: Path, data: object, message: str) -> None:
    with pytest.raises(BookInputError, match=message):
        load_scenes(_write(tmp_path / "sceny.yaml", data))


def test_book_file_takes_a_list_or_a_path_next_to_it(tmp_path: Path) -> None:
    _write(tmp_path / "ksiazki" / "sceny.yaml", SCENES)
    inline = load_book_file(_write(tmp_path / "ksiazki" / "a.yaml", {"scenes": SCENES}))
    path = load_book_file(_write(tmp_path / "ksiazki" / "b.yaml", {"scenes": "sceny.yaml"}))
    expected = [UserScene.model_validate(s) for s in SCENES]
    assert inline.input.scenes == path.input.scenes == expected


def test_book_file_reports_scene_and_other_errors_together(tmp_path: Path) -> None:
    data = {"stlye": "kawaii", "scenes": [{"title": "", "scene": "x"}]}
    with pytest.raises(BookInputError) as e:
        load_book_file(_write(tmp_path / "k.yaml", data))
    assert e.value.errors == [
        "k.yaml: stlye: nieznany klucz (literówka?)",
        "k.yaml: scenes: scena 1: title: nie może być puste",
    ]


# --- Walidacja przed API -------------------------------------------------------------------


@pytest.mark.parametrize("command", ["ideas", "generate"])
def test_conflicting_pages_stop_before_any_api_call(
    command: str,
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = main([command, *NEW, "--scenes", _scenes_file(), "--pages", "30"])
    assert code == ExitCode.VALIDATION_ERROR
    assert "--pages: podano 30, a książka ma 3 własne sceny" in capsys.readouterr().err
    assert fake_text_provider.calls == []
    assert not BOOK.exists()


def test_matching_pages_are_fine() -> None:
    assert main(["ideas", *NEW, "--scenes", _scenes_file(), "--pages", "3"]) == ExitCode.OK


def test_conflicting_pages_in_the_book_file_name_the_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    file = _write(Path("k.yaml"), {"pages": 12, "scenes": SCENES})
    code = main(["ideas", *NEW, "--config-file", str(file)])
    assert code == ExitCode.VALIDATION_ERROR
    assert "k.yaml: pages: podano 12" in capsys.readouterr().err


def test_too_many_scenes(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenes = [{"title": f"S{i}", "scene": f"lisek {i}"} for i in range(201)]
    code = main(["ideas", *NEW, "--scenes", _scenes_file(scenes)])
    assert code == ExitCode.VALIDATION_ERROR
    assert "--scenes: książka może mieć 1–200 scen (podano 201)" in capsys.readouterr().err
    assert fake_text_provider.calls == []


def test_too_few_scenes_for_kdp_with_strict(capsys: pytest.CaptureFixture[str]) -> None:
    code = main(["ideas", *NEW, "--scenes", _scenes_file(), "--strict"])
    assert code == ExitCode.VALIDATION_ERROR
    err = capsys.readouterr().err
    assert "--scenes: książka będzie miała 8 stron" in err
    assert "Minimalna liczba scen to 11" in err
    assert "--pages" not in err


def test_missing_scenes_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ideas", *NEW, "--scenes", "brak.yaml"]) == ExitCode.VALIDATION_ERROR
    assert "--scenes: nie można odczytać brak.yaml" in capsys.readouterr().err


# --- Tłumaczenie i metadane ----------------------------------------------------------------


def test_scenes_are_translated_not_invented(
    fake_text_provider: FakeTextProvider,  # noqa: F811
) -> None:
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    # Jedno wywołanie na tłumaczenie, metadane i zapas (D5), drugie to weryfikacja.
    schemas = [call.schema.__name__ for call in fake_text_provider.calls]
    assert schemas == ["_LLMUserScenes", "_Review"]
    assert "lisek Żabek budzi się w norce" in fake_text_provider.calls[0].user

    ideas = _read("ideas.json")
    assert ideas["book"]["title"] == "Dino Friends"
    own, reserve = ideas["pages"][:3], ideas["pages"][3:]
    assert [(i["id"], i["title"], i["scene"], i["source"]) for i in own] == [
        ("idea_01", "Poranek", "EN: lisek Żabek budzi się w norce", "user"),
        ("idea_02", "Rzeka", "EN: lisek płynie łódką", "user"),
        ("idea_03", "Noc", "EN: lisek patrzy na gwiazdy", "user"),
    ]
    assert own[0]["elements"] == ["EN: norka"]
    assert (own[0]["subject"], own[0]["characters"]) == ("fox", 2)
    assert [(i["id"], i["source"]) for i in reserve] == [("idea_04", "model")]
    assert ideas["diversity"]["pages"] == 3

    manifest = _read("manifest.json")
    assert manifest["input"]["pages"] == 3
    assert [s["scene"] for s in manifest["input"]["scenes"]] == [s["scene"] for s in SCENES]
    assert [p["idea_id"] for p in manifest["pages"]] == ["idea_01", "idea_02", "idea_03"]
    assert manifest["pages"][0]["prompt"].startswith("Scene: EN: lisek Żabek budzi się w norce.")


def test_manifest_seeds_the_same_scenes() -> None:
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    Path("sceny.yaml").unlink()  # manifest ma całe sceny, nie ścieżkę
    seed = str(BOOK / "manifest.json")
    assert main(["ideas", "--config-file", seed, "--output-dir", "druga"]) == ExitCode.OK
    copy = json.loads(Path("druga", BOOK.name, "manifest.json").read_text(encoding="utf-8"))
    assert copy["input"]["scenes"] == _read("manifest.json")["input"]["scenes"]


def test_scenes_are_matched_by_number(repo_config: AppConfig) -> None:
    def reversed_scenes(system: str, user: str) -> dict[str, Any]:
        data = user_scenes_response(system, user)
        data["scenes"].reverse()
        return data

    provider = FakeTextProvider([reversed_scenes])
    ideas = IdeaGenerator(provider, repo_config).generate(_spec()).ideas
    assert [i.title for i in ideas.pages[:3]] == ["Poranek", "Rzeka", "Noc"]
    assert ideas.pages[0].scene == "EN: lisek Żabek budzi się w norce"


@pytest.mark.parametrize("change", ["missing", "empty", "repeated"])
def test_incomplete_translation_retries(repo_config: AppConfig, change: str) -> None:
    def broken(system: str, user: str) -> dict[str, Any]:
        data = user_scenes_response(system, user)
        if change == "missing":
            del data["scenes"][1]
        elif change == "empty":
            data["scenes"][1]["scene"] = " "
        else:
            data["scenes"].append(data["scenes"][1])
        return data

    provider = FakeTextProvider([broken, user_scenes_response])
    result = IdeaGenerator(provider, repo_config).generate(_spec())
    assert result.attempts == 2
    assert result.usage.input_tokens == 200  # nieudana próba też kosztuje
    with pytest.raises(ProviderError, match="niepełne tłumaczenie scen"):
        IdeaGenerator(FakeTextProvider([broken]), repo_config).generate(_spec())


def test_repeated_user_scene_stays_but_reserve_may_not_repeat_it(repo_config: AppConfig) -> None:
    def response(system: str, user: str) -> dict[str, Any]:
        data = user_scenes_response(system, user)
        copy = {"title": "Kopia", "scene": data["scenes"][0]["scene"], "elements": []}
        data["reserve"] = [{**copy, **scene_tags()}]
        return data

    spec = _spec([SCENES[0], SCENES[0], SCENES[1]])
    result = IdeaGenerator(FakeTextProvider([response]), repo_config).generate(spec)
    assert [i.title for i in result.ideas.pages] == ["Poranek", "Poranek", "Rzeka"]
    assert any("0 scen zapasowych zamiast 1" in w for w in result.warnings)


def test_more_reserve_ideas_follow_the_author_style(repo_config: AppConfig) -> None:
    assert RESERVE_STYLE in build_more_prompts(_spec(), repo_config, 1, [])[1]
    invented = _spec().model_copy(update={"scenes": ()})
    assert RESERVE_STYLE not in build_more_prompts(invented, repo_config, 1, [])[1]


# --- Weryfikacja i różnorodność ------------------------------------------------------------


def _review(
    config: AppConfig, spec: BookSpec, **verdicts: dict[str, Any]
) -> tuple[ReviewResult, FakeTextProvider]:
    def review(system: str, user: str) -> dict[str, Any]:
        return review_response(user, **verdicts)

    provider = FakeTextProvider(
        [{"pages": []}], routes={"_LLMUserScenes": user_scenes_response, "_Review": review}
    )
    generator = IdeaGenerator(provider, config)
    ideas = generator.generate(spec).ideas
    return IdeaReviewer(provider, config).review(spec, ideas, generator), provider


def test_review_only_warns_about_user_scenes(repo_config: AppConfig) -> None:
    result, provider = _review(
        repo_config,
        _spec(),
        idea_01={"verdict": "reject", "reason": "scena ma napis"},
        idea_02={
            "verdict": "revise",
            "reason": "za dużo postaci",
            "revised_scene": "something else",
        },
    )
    own = result.ideas.pages[:3]
    assert [i.scene for i in own] == [f"EN: {s['scene']}" for s in SCENES]
    assert [i.id for i in own] == ["idea_01", "idea_02", "idea_03"]
    review = result.ideas.review
    assert review is not None
    assert [(f.id, f.reason) for f in review.flagged] == [
        ("idea_01", "scena ma napis"),
        ("idea_02", "za dużo postaci"),
    ]
    assert (review.rejected, review.revised) == ([], [])
    assert "Twoja scena idea_01 „Poranek”: scena ma napis" in result.warnings
    call = next(c for c in provider.calls if c.schema.__name__ == "_Review")
    assert call.user.count(AUTHOR_MARK) == 3  # zapas nie jest oznaczony


def test_rejected_reserve_is_not_replaced_by_user_scenes(repo_config: AppConfig) -> None:
    result, _ = _review(
        repo_config, _spec(), idea_04={"verdict": "reject", "reason": "poza tematem"}
    )
    assert [i.source for i in result.ideas.pages] == ["user"] * 3
    assert result.ideas.review is not None
    assert [r.reason for r in result.ideas.review.rejected] == ["poza tematem"]


def test_diversity_is_measured_but_never_balanced(repo_config: AppConfig) -> None:
    scenes = [{"title": f"S{i}", "scene": f"lisek siedzi {i}"} for i in range(10)]

    def response(system: str, user: str) -> dict[str, Any]:
        data = user_scenes_response(system, user)
        for scene in data["scenes"]:
            scene.update(scene_tags("fox", characters=1, action="sit"))
        return data

    provider = FakeTextProvider([response], routes={"_Review": approve_all})
    generator = IdeaGenerator(provider, repo_config)
    spec = _spec(scenes)
    ideas = generator.generate(spec).ideas
    result = IdeaReviewer(provider, repo_config).review(spec, ideas, generator)
    assert [i.title for i in result.ideas.pages[:10]] == [s["title"] for s in scenes]
    assert result.ideas.diversity is not None
    assert result.ideas.diversity.moved_from_reserve == result.ideas.diversity.revised == 0
    assert any("czynność „sit” na 10 z 10 stron" in w for w in result.warnings)
    assert "_Balance" not in [c.schema.__name__ for c in provider.calls]


# --- Kroki po pomysłach --------------------------------------------------------------------


def test_redo_refuses_user_scenes_but_not_reserve(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    calls = len(fake_text_provider.calls)
    code = main(["ideas", ARG, "--redo", "idea_02,idea_04"])
    assert code == ExitCode.VALIDATION_ERROR
    assert "--redo: idea_02 to Twoje sceny" in capsys.readouterr().err
    assert len(fake_text_provider.calls) == calls

    new = {"title": "Las", "scene": "A fox walks in a forest", "elements": [], **scene_tags()}
    fake_text_provider.routes["_LLMMoreIdeas"] = {"pages": [new]}
    before = _read("ideas.json")["pages"]
    assert main(["ideas", ARG, "--redo", "idea_04"]) == ExitCode.OK
    after = _read("ideas.json")["pages"]
    assert after[:3] == before[:3]
    assert (after[3]["id"], after[3]["scene"], after[3]["source"]) == (
        "idea_04",
        "A fox walks in a forest",
        "model",
    )


def test_redo_does_not_take_a_scenes_file(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    code = main(["ideas", ARG, "--redo", "idea_04", "--scenes", _scenes_file()])
    assert code == ExitCode.VALIDATION_ERROR
    assert "nie podawaj --scenes" in capsys.readouterr().err


def test_images_refuses_a_file_with_other_scenes(capsys: pytest.CaptureFixture[str]) -> None:
    file = _write(Path("k.yaml"), {"scenes": SCENES})
    assert main(["ideas", *NEW, "--config-file", str(file)]) == ExitCode.OK
    changed = [SCENES[0], {**SCENES[1], "scene": "lisek płynie kajakiem"}, SCENES[2]]
    _write(file, {"scenes": changed})
    assert main(["images", ARG, "--config-file", str(file)]) == ExitCode.VALIDATION_ERROR
    assert "k.yaml: scenes: inne niż w książce są sceny 2" in capsys.readouterr().err
    _write(file, {"scenes": SCENES[:2]})
    assert main(["images", ARG, "--config-file", str(file)]) == ExitCode.VALIDATION_ERROR
    assert "liczba scen w pliku to 2, a w książce 3" in capsys.readouterr().err


@pytest.mark.parametrize("reserve_passes", [True, False])
def test_qa_replacing_a_user_scene_warns_and_can_be_undone(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], reserve_passes: bool
) -> None:
    images = FakeImageProvider()
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: images)
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    rejected = ["Rzeka"] if reserve_passes else ["Rzeka", "Dinosaur 1"]
    _vision(monkeypatch, *rejected)
    code = main(["images", ARG, "--qa"])
    assert code == (ExitCode.OK if reserve_passes else ExitCode.PARTIAL)
    err = capsys.readouterr().err
    assert "page_02: QA odrzuciło Twoją scenę idea_02, strona ma teraz scenę idea_04" in err
    assert "page_01: QA" not in err

    manifest = _read("manifest.json")
    assert manifest["pages"][1]["idea_id"] == "idea_04"
    manifest["pages"][1]["idea_id"] = "idea_02"
    (BOOK / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    images.requests.clear()
    assert main(["images", ARG, "--no-qa"]) == ExitCode.OK
    assert [r.prompt.split("\n")[0] for r in images.requests] == ["Scene: EN: lisek płynie łódką."]


def test_qa_retry_of_a_user_scene_keeps_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    vision = _vision(monkeypatch)
    answers = iter([False])

    def reject_once(image_png: bytes, instructions: str) -> dict[str, Any]:
        issue = {"criterion": "panels", "detail": "siatka"}
        passed = next(answers, True)
        return {"passed": passed, "issues": [] if passed else [issue]}

    vision.respond = reject_once
    assert main(["ideas", *NEW, "--scenes", _scenes_file()]) == ExitCode.OK
    assert main(["images", ARG, "--qa"]) == ExitCode.OK
    assert "odrzuciło Twoją scenę" not in capsys.readouterr().err
    assert [p["idea_id"] for p in _read("manifest.json")["pages"]] == [
        "idea_01",
        "idea_02",
        "idea_03",
    ]
