"""FR-27: bohaterowie książki (`--character`)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from openai.lib._pydantic import to_strict_json_schema
from pydantic import BaseModel

from kdp_studio import cli
from kdp_studio.book_input import (
    BookInputError,
    load_book_file,
    load_character,
    parse_character_flags,
)
from kdp_studio.characters import (
    cast_ids,
    image_anchors,
    mentions,
    references,
    scene_cast,
    without_names,
)
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig
from kdp_studio.models import (
    BookIdeas,
    BookMetadata,
    BookSpec,
    Character,
    PageIdea,
    UserScene,
)
from kdp_studio.pipeline.belongs_to import belongs_to_prompt
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.cover_front import color_prompt
from kdp_studio.pipeline.diversity import (
    DiversityLimits,
    diversity_report,
    measure,
    redo_hints,
    swap_with_reserve,
)
from kdp_studio.pipeline.front_matter import instructions_prompt, title_prompt
from kdp_studio.pipeline.idea_review import (
    IdeaReviewer,
    _Balance,
    _Review,
    build_balance_prompts,
    build_review_prompts,
)
from kdp_studio.pipeline.ideas import (
    IdeaGenerator,
    _LLMIdeas,
    _LLMMoreIdeas,
    _LLMUserScenes,
    build_more_prompts,
    build_prompts,
    build_scenes_prompts,
)
from kdp_studio.pipeline.prompts import PromptBuilder
from kdp_studio.pipeline.qa import (
    belongs_to_instructions,
    qa_instructions,
    title_page_instructions,
)
from kdp_studio.providers.base import ImageRequest, ImageResult
from kdp_studio.providers.fake import FakeTextProvider, FakeVisionProvider
from kdp_studio.validation import InputValidationError, ValidationResult, validate_book_spec
from tests.conftest import (
    CoverVision,
    banner_texts_response,
    llm_ideas_response,
    review_response,
    scene_tags,
    user_scenes_response,
)
from tests.test_aplus import GOOD
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)
from tests.test_generate_cover import PagesAndCover

FELIKS = Character(
    name="Feliks",
    look="a small ginger kitten with a striped scarf and a bell on the collar",
    personality="ciekawski, trochę niezdarny",
)
ZABEK = Character(name="Żabek", look="plump badger, round glasses, patched vest")
HEROES = (FELIKS, ZABEK)
BOOK = Path("output/przygody_przedszkole_kawaii_letter")
NEW = ["--theme", "Przygody", "--age", "przedszkole", "--style", "kawaii"]
Responses = dict[str, Any]


def _spec(characters: tuple[Character, ...] = HEROES, pages: int = 10) -> BookSpec:
    return BookSpec(
        theme="Przygody",
        age="wczesnoszkolne",
        style="cozy",
        format="square",
        pages=pages,
        front_matter_pages=2,
        characters=characters,
    )


def _idea(number: int, cast: list[str] | None = None, **fields: Any) -> PageIdea:
    values: dict[str, Any] = {
        "id": f"idea_{number:02d}",
        "title": f"Feliks {number}",
        "scene": f"Feliks and ŻABEK build snowman {number}",
        "elements": ["Feliks", f"snowman{number}"],
        "subject": "kitten",
        "characters": 2,
        "cast": cast,
    }
    return PageIdea(**{**values, **fields})


def _ideas(pages: list[PageIdea], title: str = "Feliks's Winter") -> BookIdeas:
    return BookIdeas(
        book=BookMetadata(title=title, subtitle="", description="d", keywords=[]), pages=pages
    )


def _write(path: Path, data: object) -> Path:
    text = data if isinstance(data, str) else yaml.safe_dump(data, allow_unicode=True)
    path.write_text(text, encoding="utf-8")
    return path


def _read(name: str) -> dict[str, Any]:
    data = json.loads((BOOK / name).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _cast_response(count: int, cast: list[str], scene: str = "Feliks rides sled") -> Responses:
    response = llm_ideas_response(count)
    for number, page in enumerate(response["pages"], start=1):
        page.update(cast=cast, scene=f"{scene} {number}")
    return response


# --- Plik i flaga --------------------------------------------------------------------------


def test_text_flag_is_only_the_look() -> None:
    assert parse_character_flags(["  small fox \n with a hat "]) == [
        Character(look="small fox with a hat")
    ]


@pytest.mark.parametrize("suffix", ["yaml", "md"])
def test_file_gives_both_layers(tmp_path: Path, suffix: str) -> None:
    data = {"look": FELIKS.look, "name": "Feliks", "personality": FELIKS.personality}
    text = f"# Look\n{FELIKS.look}\n\n## Name\nFeliks\n\n# PERSONALITY\n{FELIKS.personality}\n"
    path = _write(tmp_path / f"lisek.{suffix}", data if suffix == "yaml" else text)
    assert parse_character_flags([f"@{path}"]) == [FELIKS]


@pytest.mark.parametrize(
    ("name", "content", "message"),
    [
        ("a.md", "Feliks is a small fox", "a.md: tekst bez nagłówka"),
        ("a.md", "# Look\nfox\n# Look\ncat", "a.md: powtórzony nagłówek Look"),
        ("a.md", "# Look\nfox\n# Nmae\nFeliks", "a.md: nmae: nieznany klucz"),
        ("a.md", "# Name\nFeliks", "a.md: look: brak wymaganego pola"),
        ("a.yaml", "{look: ' '}", "a.yaml: look: nie może być puste"),
        ("a.yaml", "- look", "a.yaml: oczekiwano pól look, name i personality"),
        ("a.yaml", "look: [", "a.yaml: to nie jest poprawny YAML"),
    ],
)
def test_bad_character_files(tmp_path: Path, name: str, content: str, message: str) -> None:
    with pytest.raises(BookInputError) as e:
        load_character(_write(tmp_path / name, content))
    assert message in e.value.errors[0]


def test_character_file_must_be_utf8(tmp_path: Path) -> None:
    path = tmp_path / "a.md"
    path.write_bytes("# Look\nżaba".encode("cp1250"))
    with pytest.raises(BookInputError, match="to nie jest plik w UTF-8"):
        load_character(path)


def test_book_file_takes_descriptions_and_files_next_to_it(tmp_path: Path) -> None:
    _write(tmp_path / "zabek.yaml", {"name": "Żabek", "look": ZABEK.look})
    data = {"characters": [FELIKS.model_dump(), {"file": "zabek.yaml"}]}
    loaded = load_book_file(_write(tmp_path / "k.yaml", data))
    assert loaded.input.characters == list(HEROES)
    empty = load_book_file(_write(tmp_path / "pusty.yaml", {"characters": []}))
    assert empty.input.characters is None


def test_book_file_reports_every_bad_character(tmp_path: Path) -> None:
    data = {
        "stlye": "kawaii",
        "characters": [
            {"name": "Feliks"},
            {"file": "brak.yaml"},
            {"file": "x.yaml", "look": "fox"},
            "fox",
        ],
    }
    with pytest.raises(BookInputError) as e:
        load_book_file(_write(tmp_path / "k.yaml", data))
    errors = e.value.errors
    assert errors[0] == "k.yaml: stlye: nieznany klucz (literówka?)"
    assert errors[1] == "k.yaml: characters: bohater 1: look: brak wymaganego pola"
    assert errors[2].startswith("k.yaml: characters: bohater 2: nie można odczytać")
    assert errors[3].startswith("k.yaml: characters: bohater 3: file to ścieżka")
    assert errors[4].startswith("k.yaml: characters: bohater 4: oczekiwano pól")
    with pytest.raises(BookInputError, match="oczekiwano listy bohaterów"):
        load_book_file(_write(tmp_path / "k.yaml", {"characters": "fox"}))


# --- Walidacja -----------------------------------------------------------------------------


def _validate(
    config: AppConfig, *characters: Character, scenes: tuple[UserScene, ...] = ()
) -> ValidationResult:
    return validate_book_spec(
        theme="Przygody",
        age="przedszkole",
        style="kawaii",
        format="square",
        pages=len(scenes) or 30,
        strict=False,
        config=config,
        characters=characters,
        scenes=scenes,
    )


@pytest.mark.parametrize(
    ("characters", "message"),
    [
        ([Character(look=f"fox {i}") for i in range(4)], "najwyżej 3 bohaterów (podano 4)"),
        (
            [Character(name="Zabek", look="fox"), Character(name="żabek", look="cat")],
            "imiona bohaterów muszą być różne",
        ),
        ([Character(look="fox"), Character(look="Fox")], "muszą się różnić wyglądem"),
        (
            [FELIKS, Character(name="Rudi", look="fox, brother of Feliks")],
            "bohater 2: wygląd zawiera imię „Feliks”",
        ),
    ],
)
def test_invalid_characters(
    repo_config: AppConfig, characters: list[Character], message: str
) -> None:
    with pytest.raises(InputValidationError) as e:
        _validate(repo_config, *characters)
    assert [error for error in e.value.errors if message in error]
    assert all(error.startswith("--character: ") for error in e.value.errors)


def test_polish_or_long_look_is_a_warning(repo_config: AppConfig) -> None:
    result = _validate(
        repo_config, Character(look="mały lisek"), Character(look="fox " + "x" * 300)
    )
    assert "bohater 1: opisz wygląd po angielsku" in result.warnings[0]
    assert "bohater 2: wygląd ma 304 znaków" in result.warnings[1]


def test_scene_may_only_name_known_characters(repo_config: AppConfig) -> None:
    scene = UserScene(title="a", scene="b", characters=["feliks", "Felix"])
    with pytest.raises(InputValidationError) as e:
        _validate(repo_config, FELIKS, scenes=(scene,))
    assert (
        "--scenes: scena 1: nieznany bohater „Felix” (bohaterowie książki: Feliks)"
        in e.value.errors
    )
    with pytest.raises(InputValidationError, match="książka nie ma bohaterów"):
        _validate(repo_config, scenes=(scene,))


# --- Imiona i odnośniki ----------------------------------------------------------------------


def test_references_come_from_the_look() -> None:
    assert references(HEROES) == ["the small ginger kitten", "the plump badger"]
    unnamed = [Character(look="fox with a hat"), Character(look="a fox with a scarf")]
    assert cast_ids(unnamed) == ["character 1", "character 2"]
    assert references(unnamed) == ["the fox with a hat", "the fox with a scarf"]


@pytest.mark.parametrize(
    ("name", "text", "expected"),
    [
        ("Feliks", "Feliks's sled, FELIKS!", "the red fox's sled, the red fox!"),
        ("Feliks", "Feliksa and Pre-Feliksowy", "Feliksa and Pre-Feliksowy"),
        ("Żabek", "Zabek and Żabek", "the red fox and the red fox"),
        ("Luna Mae", "near Luna  Mae", "near the red fox"),
        ("Cookie", "Cookie bakes a cookie", "the red fox bakes a cookie"),
        ("feliks", "feliks and Feliks", "the red fox and the red fox"),
    ],
)
def test_names_become_references(name: str, text: str, expected: str) -> None:
    hero = Character(name=name, look="red fox, green hat")
    assert without_names(text, [hero]) == expected
    assert mentions(text, name) is (text != expected)


def test_longer_name_wins_and_unnamed_ids_are_replaced_too() -> None:
    heroes = [
        Character(name="Luna", look="owl"),
        Character(name="Luna Mae", look="fox"),
        Character(look="bear"),
    ]
    text = without_names("Luna Mae, Luna and character 3", heroes)
    assert text == "the fox, the owl and the bear"


def test_anchors_with_a_name_are_dropped_in_any_case() -> None:
    assert image_anchors(["kitchen", "feliks house"], HEROES) == ["kitchen"]


def test_scene_cast_keeps_only_book_characters() -> None:
    assert scene_cast(HEROES, ["zabek", "FELIKS", "Żabek", "bird"]) == ["Żabek", "Feliks"]
    assert scene_cast((), ["Feliks"]) is None


# --- Prompty obrazu --------------------------------------------------------------------------


def test_look_is_the_same_on_every_page(repo_config: AppConfig) -> None:
    builder = PromptBuilder(_spec(), repo_config)
    prompts = builder.build(_ideas([_idea(1, ["Feliks"]), _idea(2, [])]))
    line = next(x for x in prompts.style_block.split("\n") if x.startswith("Characters: "))
    assert "(1) a small ginger kitten with a striped scarf" in line
    assert "(2) plump badger, round glasses, patched vest" in line
    assert all(line in page.prompt for page in prompts.pages)
    assert "Characters:" not in PromptBuilder(_spec(()), repo_config).style_block


def test_names_and_personality_never_reach_image_prompts(repo_config: AppConfig) -> None:
    spec = _spec()
    ideas = _ideas([_idea(i, ["Feliks"]) for i in range(1, 4)])
    frame, frame_elements = belongs_to_prompt(spec, repo_config, ideas)
    title, title_elements = title_prompt(spec, repo_config, ideas)
    instructions, subject = instructions_prompt(spec, repo_config, ideas)
    prompts = [
        *(page.prompt for page in PromptBuilder(spec, repo_config).build(ideas).pages),
        frame,
        title,
        instructions,
        color_prompt(spec, repo_config, ideas.pages[0].scene),
    ]
    for prompt in prompts:
        assert not re.search("feliks|żabek|zabek|ciekawski", prompt, re.IGNORECASE), prompt
        assert "small ginger kitten" in prompt
    assert frame_elements[0] == title_elements[0] == subject == "small ginger kitten"
    assert "a coloring book about the small ginger kitten's winter" in frame


# --- Pomysły ---------------------------------------------------------------------------------


@pytest.mark.parametrize("schema", [_LLMIdeas, _LLMMoreIdeas, _LLMUserScenes, _Review, _Balance])
def test_cast_is_required_in_strict_schemas(schema: type[BaseModel]) -> None:
    """Testowe odpowiedzi mogą pominąć `cast`, ale API musi go zawsze zwracać."""
    strict = to_strict_json_schema(schema)
    with_cast = [
        definition
        for definition in strict["$defs"].values()
        if {"cast", "revised_cast"} & set(definition["properties"])
    ]
    assert with_cast
    for definition in with_cast:
        assert set(definition["required"]) == set(definition["properties"])
        assert all("default" not in p for p in definition["properties"].values())


def test_text_prompts_have_both_layers_and_the_share(repo_config: AppConfig) -> None:
    spec = _spec()
    pages = [_idea(1, ["Feliks"]), _idea(2, [])]
    issues = measure(pages, DiversityLimits.from_config(spec, repo_config))
    for _, user in (
        build_prompts(spec, repo_config),
        build_more_prompts(spec, repo_config, 2, []),
        build_review_prompts(spec, repo_config, pages, []),
        build_balance_prompts(spec, repo_config, pages, issues, 1),
    ):
        assert '"id": "Feliks", "reference": "the small ginger kitten"' in user
        assert '"personality": "ciekawski, trochę niezdarny"' in user
        assert "At least 70% of the pages" in user
        assert "a copyrighted character or a real person" in user
    system, user = build_review_prompts(spec, repo_config, pages, [])
    assert "7. Recurring characters" in system
    assert "| cast: Feliks" in user and "| cast: none" in user
    assert "Recurring characters" not in build_prompts(_spec(()), repo_config)[1]


def test_generated_cast_uses_the_book_names(repo_config: AppConfig) -> None:
    provider = FakeTextProvider([_cast_response(12, ["feliks", "a bird"])])
    ideas = IdeaGenerator(provider, repo_config).generate(_spec()).ideas
    assert all(idea.cast == ["Feliks"] for idea in ideas.pages)
    ideas = IdeaGenerator(provider, repo_config).generate(_spec(())).ideas
    assert all(idea.cast is None for idea in ideas.pages)


def test_own_scenes_set_their_cast(repo_config: AppConfig) -> None:
    def response(system: str, user: str) -> Responses:
        data = user_scenes_response(system, user)
        for scene in data["scenes"]:
            scene["cast"] = ["Feliks"]
        return data

    scenes = (
        UserScene(title="a", scene="Żabek śpi", characters=["zabek"]),
        UserScene(title="b", scene="Feliks biegnie"),
    )
    spec = _spec(pages=2).model_copy(update={"scenes": scenes})
    system, user = build_scenes_prompts(spec, repo_config)
    assert "replace the name of" in system and '"characters": ["zabek"]' in user
    assert "At least 70%" not in user  # scen autora program nie zmienia
    ideas = IdeaGenerator(FakeTextProvider([response]), repo_config).generate(spec).ideas
    assert [idea.cast for idea in ideas.pages[:2]] == [["Żabek"], ["Feliks"]]
    without = spec.model_copy(update={"characters": ()})
    assert '"characters"' not in build_scenes_prompts(without, repo_config)[1]


# --- Różnorodność i weryfikacja ----------------------------------------------------------------


def _limits(config: AppConfig) -> DiversityLimits:
    return DiversityLimits.from_config(_spec(), config)


def test_share_is_measured_and_fixed_from_reserve(repo_config: AppConfig) -> None:
    limits = _limits(repo_config)
    pages = [_idea(i, ["Feliks"] if i <= 5 else []) for i in range(1, 11)]
    issue = next(i for i in measure(pages, limits) if i.kind == "cast")
    assert (issue.count, issue.limit, issue.excess) == (5, 7, 2)
    assert issue.ids == tuple(f"idea_{i:02d}" for i in range(6, 11))
    assert issue.message() == "strony z bohaterem książki: 5 z 10, wymagane co najmniej 7"
    assert "Change 2 of these ideas" in issue.instruction()

    reserve = [_idea(i, ["Żabek"]) for i in (11, 12)]
    book, _, moved = swap_with_reserve(pages, reserve, limits)
    assert moved == 2 and not [i for i in measure(book, limits) if i.kind == "cast"]
    assert diversity_report(book, limits).cast == {"Feliks": 5, "Żabek": 2}
    assert diversity_report(pages, limits).cast == {"Feliks": 5, "Żabek": 0}


def test_pages_without_cast_data_or_heroes_are_not_measured(repo_config: AppConfig) -> None:
    pages = [_idea(i) for i in range(1, 11)]
    assert not [i for i in measure(pages, _limits(repo_config)) if i.kind == "cast"]
    tagged = [_idea(i, []) for i in range(1, 11)]
    plain = DiversityLimits.from_config(_spec(()), repo_config)
    assert not [i for i in measure(tagged, plain) if i.kind == "cast"]
    assert diversity_report(tagged, plain).cast == {}


def test_outfit_has_no_element_limit(repo_config: AppConfig) -> None:
    limits = _limits(repo_config)
    pages = [_idea(i, ["Feliks"], elements=["striped scarf", "tree"]) for i in range(1, 11)]
    assert [i.value for i in measure(pages, limits) if i.kind == "element"] == ["tree"]
    hints = redo_hints(pages, limits, 10, 1)
    assert 'do not use the object "tree"' in hints


def test_redo_hints_ask_for_missing_heroes(repo_config: AppConfig) -> None:
    pages = [_idea(i, ["Feliks"] if i <= 5 else []) for i in range(1, 9)]
    hints = redo_hints(pages, _limits(repo_config), 10, 2)
    assert "at least 2 of the new ideas show a recurring character of the book" in hints


def test_revision_and_balance_update_the_cast(repo_config: AppConfig) -> None:
    def review(system: str, user: str) -> Responses:
        revised = {"revised_scene": "The plump badger skates", "revised_cast": ["Zabek"]}
        return review_response(user, idea_01={"verdict": "revise", "reason": "strój", **revised})

    def balance(system: str, user: str) -> Responses:
        candidates = re.search(r"recurring character takes part.*Candidates: ([^.]+)\.", user)
        assert candidates is not None
        ideas = [
            {
                "id": idea_id,
                "title": f"Nowy {idea_id}",
                "scene": f"The small ginger kitten finds {idea_id}",
                "elements": [f"map {idea_id}"],
                "reason": "dodany bohater",
                "cast": ["Feliks"],
                **scene_tags("kitten", characters=2),
            }
            for idea_id in candidates.group(1).split(", ")
        ]
        return {"ideas": ideas}

    response = _cast_response(12, [])
    provider = FakeTextProvider([response], routes={"_Review": review, "_Balance": balance})
    generator = IdeaGenerator(provider, repo_config)
    spec = _spec()
    ideas = generator.generate(spec).ideas
    result = IdeaReviewer(provider, repo_config).review(spec, ideas, generator)
    assert result.ideas.pages[0].cast == ["Żabek"]
    assert result.ideas.diversity is not None
    assert result.ideas.diversity.cast == {"Feliks": 6, "Żabek": 1}
    assert not [w for w in result.warnings if "bohaterem" in w]


# --- QA ----------------------------------------------------------------------------------------


def test_qa_checks_the_characters_of_the_page(repo_config: AppConfig) -> None:
    spec = _spec()
    shown = qa_instructions(spec, repo_config, _idea(1, ["feliks"]))
    assert "- character_mismatch: a character listed at the end is missing" in shown
    assert shown.endswith(f"Characters on this page:\n- {FELIKS.look}\n")
    # Scena ma te same odnośniki co prompt obrazu, imiona zostają tylko w tytule strony.
    assert "Feliks 1. the small ginger kitten and the plump badger build" in shown

    assert "character_mismatch" not in qa_instructions(spec, repo_config, _idea(1, []))
    assert "character_mismatch" not in qa_instructions(_spec(()), repo_config, _idea(1))
    unknown = qa_instructions(spec, repo_config, _idea(1))
    assert "Characters that may appear:" in unknown and "is missing from the page" not in unknown


def test_front_page_qa_checks_drawn_characters(repo_config: AppConfig) -> None:
    for text in (
        belongs_to_instructions(_spec(), repo_config, ["kitten"]),
        title_page_instructions(_spec(), repo_config, ["kitten"], "Winter"),
    ):
        assert "character_mismatch" in text and "is missing from the page" not in text
        assert ZABEK.look in text


# --- CLI ---------------------------------------------------------------------------------------


def _book_file() -> str:
    data = {"characters": [c.model_dump(exclude_none=True) for c in HEROES]}
    return str(_write(Path("k.yaml"), data))


def test_ideas_save_characters_and_redo_keeps_them(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_text_provider.routes["_LLMIdeas"] = _cast_response(40, ["Feliks"])
    assert main(["ideas", *NEW, "--pages", "12", "--config-file", _book_file()]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "Feliks (the small ginger kitten), Żabek (the plump badger)." in out
    assert "strony z bohaterami: Feliks 12, Żabek 0" in out
    manifest = _read("manifest.json")
    assert [c["name"] for c in manifest["input"]["characters"]] == ["Feliks", "Żabek"]
    prompt = manifest["pages"][0]["prompt"]
    assert prompt.startswith("Scene: the small ginger kitten rides sled 1.")
    assert "Feliks" not in prompt and "\nCharacters: " in prompt

    new = {"title": "Las", "scene": "Żabek walks", "elements": [], "cast": ["Żabek"]}
    fake_text_provider.routes["_LLMMoreIdeas"] = {"pages": [{**new, **scene_tags()}]}
    assert main(["ideas", str(BOOK), "--redo", "idea_02"]) == ExitCode.OK
    more = next(c for c in fake_text_provider.calls if c.schema.__name__ == "_LLMMoreIdeas")
    assert '"id": "Feliks"' in more.user
    assert _read("ideas.json")["pages"][1]["cast"] == ["Żabek"]
    assert _read("prompts.json")["pages"][1]["prompt"].startswith("Scene: the plump badger walks.")


def test_flags_replace_the_file_and_manifest_seeds_the_same_book() -> None:
    flags = ["--character", "small fox, red hat", "--character", "old owl"]
    args = ["ideas", *NEW, "--pages", "12", "--no-review-ideas"]
    assert main([*args, "--config-file", _book_file(), *flags]) == ExitCode.OK
    saved = _read("manifest.json")["input"]
    assert [c["look"] for c in saved["characters"]] == ["small fox, red hat", "old owl"]
    assert "characters" in saved["overrides"]

    seed = str(BOOK / "manifest.json")
    assert main(["ideas", "--config-file", seed, "--output-dir", "druga"]) == ExitCode.OK
    copy = json.loads(Path("druga", BOOK.name, "manifest.json").read_text(encoding="utf-8"))
    assert copy["input"]["characters"] == saved["characters"]


@pytest.mark.parametrize("command", ["ideas", "generate"])
@pytest.mark.parametrize(
    ("values", "message"),
    [
        (["@brak.md"], "--character: nie można odczytać brak.md"),
        ([" "], "--character: bohater 1: look: nie może być puste"),
        (["a", "b", "c", "d"], "--character: najwyżej 3 bohaterów"),
    ],
)
def test_bad_flags_stop_before_any_api_call(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
    command: str,
    values: list[str],
    message: str,
) -> None:
    flags = [part for value in values for part in ("--character", value)]
    assert main([command, *NEW, *flags]) == ExitCode.VALIDATION_ERROR
    assert message in capsys.readouterr().err
    assert fake_text_provider.calls == []
    assert not BOOK.exists()


def test_errors_from_the_book_file_name_the_file(capsys: pytest.CaptureFixture[str]) -> None:
    file = _write(Path("k.yaml"), {"characters": [{"look": f"fox {i}"} for i in range(4)]})
    assert main(["ideas", *NEW, "--config-file", str(file)]) == ExitCode.VALIDATION_ERROR
    assert "k.yaml: characters: najwyżej 3 bohaterów" in capsys.readouterr().err


def test_steps_refuse_other_characters(capsys: pytest.CaptureFixture[str]) -> None:
    file = _book_file()
    args = ["ideas", *NEW, "--pages", "12", "--no-review-ideas"]
    assert main([*args, "--config-file", file]) == ExitCode.OK
    assert (
        main(["ideas", str(BOOK), "--redo", "idea_01", "--character", "fox"])
        == ExitCode.VALIDATION_ERROR
    )
    assert "nie podawaj --character" in capsys.readouterr().err
    _write(Path(file), {"characters": [{"look": "old owl"}]})
    assert main(["images", str(BOOK), "--config-file", file]) == ExitCode.VALIDATION_ERROR
    assert "k.yaml: characters: inni bohaterowie niż w książce" in capsys.readouterr().err


def test_images_refuses_an_unknown_name_in_cast(capsys: pytest.CaptureFixture[str]) -> None:
    args = ["ideas", *NEW, "--pages", "12", "--no-review-ideas"]
    assert main([*args, "--config-file", _book_file()]) == ExitCode.OK
    ideas = _read("ideas.json")
    ideas["pages"][2]["cast"] = ["Felix"]
    (BOOK / "ideas.json").write_text(json.dumps(ideas), encoding="utf-8")
    assert main(["images", str(BOOK)]) == ExitCode.VALIDATION_ERROR
    assert (
        "idea_03: cast: nieznany bohater „Felix” (bohaterowie: Feliks, Żabek)"
        in capsys.readouterr().err
    )


def test_no_image_request_of_a_whole_book_has_a_name(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Strony, strony wstępne (FR-14, FR-23), okładka (FR-15) i A+ (FR-24)."""
    prompts: list[str] = []
    images = PagesAndCover()

    class Recorder(PagesAndCover):
        def generate(self, req: ImageRequest) -> ImageResult:
            prompts.append(req.prompt)
            return images.generate(req)

    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: Recorder())
    vision = FakeVisionProvider(CoverVision())
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)

    response = _cast_response(40, ["Feliks"])
    response["book"]["title"] = "Feliks and Friends"
    response["theme_anchors"] = ["Feliks", "snow"]
    for page in response["pages"]:
        page["elements"].append("Feliks")
    fake_text_provider.routes["_LLMIdeas"] = response
    fake_text_provider.routes["_AplusTexts"] = GOOD
    fake_text_provider.routes["_AplusBannerTexts"] = banner_texts_response()
    steps = ["--front-matter", "--instructions", "--cover"]
    book = ["generate", *NEW, "--pages", "6", "--config-file", _book_file()]
    assert main([*book, *steps]) == ExitCode.OK
    assert main(["belongs-to", str(BOOK)]) == ExitCode.OK
    generated = len(prompts)
    assert main(["aplus", str(BOOK), "--color-page"]) == ExitCode.OK
    colored = len(prompts)
    assert main(["aplus", str(BOOK), "--feature-images", "--no-qa"]) == ExitCode.OK
    columns = len(prompts)
    assert main(["aplus", str(BOOK), "--layout", "banners", "--no-qa"]) == ExitCode.OK

    # 6 stron, tytułowa, instrukcja, przód i tył okładki, FR-14; potem kolor, 3 kolumny A+
    # i w układzie banners jeszcze raz kolor (ostatni krok go nie miał) i tło.
    assert generated >= 11 and (colored - generated, columns - colored) == (1, 3)
    assert len(prompts) - columns == 2
    for prompt in prompts:
        assert not re.search("feliks|żabek|ciekawski", prompt, re.IGNORECASE), prompt
    assert any("The book is about snow;" in prompt for prompt in prompts)
