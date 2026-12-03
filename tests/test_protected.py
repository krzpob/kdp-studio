"""FR-21: chronione postacie, marki i produkty."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, ConfigError, load_config
from kdp_studio.models import BookSpec, PageIdea
from kdp_studio.pipeline.book import spec_from_manifest
from kdp_studio.pipeline.idea_review import IdeaReviewer
from kdp_studio.pipeline.ideas import IdeaGenerator, build_prompts
from kdp_studio.pipeline.manifest import ManifestWriter
from kdp_studio.pipeline.prompts import FIXED_CONSTRAINTS, PromptBuilder
from kdp_studio.pipeline.protected import (
    ProtectedNames,
    book_names,
    make_theme_check,
    spec_decision,
    theme_decision,
)
from kdp_studio.pipeline.qa import QAChecker, qa_instructions
from kdp_studio.providers.base import ProviderError
from kdp_studio.providers.fake import FakeTextProvider, FakeVisionProvider
from kdp_studio.services.errors import DataError
from kdp_studio.services.fonts import check_glyphs
from kdp_studio.validation import InputValidationError, validate_book_spec
from tests.conftest import (
    ConfigDirFactory,
    approve_all,
    fake_settings,
    llm_ideas_response,
    review_response,
)
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy CLI)

BASE = ["generate", "--age", "przedszkole", "--style", "kawaii", "--pages", "24"]
GRINCH_DIR = Path("output/grinch_na_swieta_przedszkole_kawaii_letter")

POOH: dict[str, Any] = {
    "name": "Winnie-the-Pooh",
    "forms": ["Winnie the Pooh", "Pooh", "Kubuś Puchatek", "Kubusia Puchatka"],
    "generic": "teddy bears and woodland animals",
    "public_domain": {
        "markets": ["US"],
        "styles": ["cozy", "chibi"],
        "characters": ["Pooh", "Piglet"],
        "look": {
            "Pooh": "small round teddy bear with short limbs, wearing no clothes",
            "Piglet": "very small piglet in a striped knitted jumper",
        },
        "avoid": ["red shirt", "animated film character design"],
        "source": "https://web.law.duke.edu/cspd/publicdomainday/2022/bcvpd/",
        "checked": "2026-11-17",
    },
}


def _spec(theme: str = "Dinozaury", pages: int = 10, **overrides: Any) -> BookSpec:
    data: dict[str, Any] = {
        "theme": theme,
        "age": "przedszkole",
        "style": "kawaii",
        "format": "square",
        "pages": pages,
        "front_matter_pages": 2,
        **overrides,
    }
    return BookSpec(**data)


def _names(config: AppConfig, text: str) -> list[str]:
    return [hit.name for hit in ProtectedNames.from_config(config).find(text)]


def _pooh_config(config_dir: ConfigDirFactory, **extra: Any) -> AppConfig:
    return load_config(config_dir(protected_names={"names": [POOH]}, **extra))


# --- Dopasowanie --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Grinch na święta", ["Grinch"]),
        ("Święta bez Grincha", ["Grinch"]),
        ("The Grinch's sleigh", ["Grinch"]),
        ("LEGO city", ["LEGO"]),
        ("lego bricks and Legos", ["LEGO"]),
        ("Pies na legowisku", []),
        ("Kubuś i jego miś", []),
        ("Przygody Kubusia Puchatka", ["Winnie-the-Pooh"]),
        ("Kubuś Puchatek", ["Winnie-the-Pooh"]),
        ("Świnka Peppa w ogrodzie", ["Peppa Pig"]),
        ("Kotki w kuchni", []),
    ],
)
def test_find_whole_words_with_polish_forms(
    repo_config: AppConfig, text: str, expected: list[str]
) -> None:
    assert _names(repo_config, text) == expected


def test_model_terms_are_whole_words_too(repo_config: AppConfig) -> None:
    names = ProtectedNames.from_config(repo_config).with_terms(["Zorro", "Grinch", " "])
    assert names.find("a zorrofan") == []
    [hit] = names.find("Zorro mask")
    assert (hit.name, hit.source) == ("Zorro", "model")
    assert names.find("Grinch")[0].source == "list"  # lista zna nazwę, model jej nie dubluje


def test_repo_list_loads(repo_config: AppConfig) -> None:
    entries = repo_config.protected_names.names
    assert {"LEGO", "Barbie", "Grinch", "Winnie-the-Pooh"} <= {e.name for e in entries}
    assert all(e.public_domain is None for e in entries)  # lista startowa nie włącza wyjątku


# --- Walidacja konfiguracji ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("names", "message"),
    [
        ([{"name": "", "generic": "x"}], "names.0.name"),
        (
            [
                {"name": "Grinch", "generic": "x"},
                {"name": "Other", "forms": ["grinch"], "generic": "y"},
            ],
            "zdublowana forma „grinch”",
        ),
        ([{"name": "Grinch", "forms": ["Grincha", "Grincha"], "generic": "x"}], "zdublowana"),
        (
            [{**POOH, "public_domain": {**POOH["public_domain"], "styles": ["nope"]}}],
            "public_domain.styles: nieznane style nope",
        ),
        (
            [{**POOH, "public_domain": {**POOH["public_domain"], "markets": ["XX"]}}],
            "public_domain.markets: nieznane rynki XX",
        ),
        (
            [{**POOH, "public_domain": {**POOH["public_domain"], "look": {"Pooh": "bear"}}}],
            "postacie bez opisu wyglądu (look): Piglet",
        ),
        (
            [
                {
                    **POOH,
                    "public_domain": {
                        k: v for k, v in POOH["public_domain"].items() if k != "source"
                    },
                }
            ],
            "source",
        ),
    ],
)
def test_invalid_list_is_config_error(
    config_dir: ConfigDirFactory, names: list[dict[str, Any]], message: str
) -> None:
    with pytest.raises(ConfigError, match="protected_names") as error:
        load_config(config_dir(protected_names={"names": names}))
    assert message in str(error.value)


def test_missing_list_file_is_config_error(config_dir: ConfigDirFactory) -> None:
    directory = config_dir()
    (directory / "protected_names.yaml").unlink()
    with pytest.raises(ConfigError, match="brak pliku konfiguracji"):
        load_config(directory)


# --- Temat i wyjątek domeny publicznej ----------------------------------------------------


def test_public_domain_allowed_market_and_style(config_dir: ConfigDirFactory) -> None:
    config = _pooh_config(config_dir)
    decision = theme_decision("Kubuś Puchatek", "US", "cozy", config)
    assert decision.mode == "public_domain"
    assert decision.reasons == []
    check = make_theme_check(decision, ["Winnie-the-Pooh"], "")
    assert check is not None
    assert (check.mode, check.market, check.style) == ("public_domain", "US", "cozy")
    assert check.checked == "2026-11-17" and check.source and check.source.startswith("https")
    spec = _spec("Kubuś Puchatek", style="cozy")
    names = book_names(config, spec, check)
    idea = PageIdea(
        id="idea_01",
        title="Pooh's picnic",
        scene="A small round teddy bear eating honey",
        elements=["honey pot"],
    )
    assert names.idea_problems(idea) == []  # imię wolno tylko w tytule strony
    piglet = idea.model_copy(update={"scene": "Piglet waving"})
    assert names.idea_problems(piglet) == ["scene: Piglet (Winnie-the-Pooh)"]
    assert "small round teddy bear" in build_prompts(spec, config)[1]
    assert "red shirt" in qa_instructions(spec, config, idea)  # cechy wersji chronionej tylko do QA
    assert "red shirt" not in PromptBuilder(spec, config).page_prompt(idea).prompt


@pytest.mark.parametrize(
    ("market", "style", "reason"),
    [
        ("US", "cartoon", "styl cartoon nie jest dozwolony"),
        ("UK", "cozy", "rynek UK nie jest dozwolony"),
        ("US", "nowy", "styl nowy nie jest dozwolony"),  # nowy styl: zablokowany, póki nie dodany
    ],
)
def test_public_domain_outside_market_or_style_is_generic(
    config_dir: ConfigDirFactory, repo_config: AppConfig, market: str, style: str, reason: str
) -> None:
    styles = yaml.safe_load((Path(__file__).parents[1] / "config/styles.yaml").read_text("utf-8"))
    styles["nowy"] = styles["cozy"]
    config = _pooh_config(config_dir, styles=styles)
    decision = theme_decision("Kubuś Puchatek", market, style, config)
    assert decision.mode == "generic"
    [message] = decision.reasons
    assert message.startswith(f"Kubuś Puchatek: {reason}")
    assert message.endswith("książka powstanie dla tematu ogólnego")
    result = validate_book_spec(
        theme="Kubuś Puchatek",
        age="przedszkole",
        style=style,
        format="square",
        pages=30,
        strict=False,
        config=config,
        market=market,
    )
    assert message in result.warnings
    names = book_names(config, result.spec)
    assert names.titles.find("Pooh's picnic")  # bez wyjątku imię nie może być nawet w tytule


def test_strict_theme_is_validation_error(repo_config: AppConfig) -> None:
    with pytest.raises(InputValidationError) as error:
        validate_book_spec(
            theme="Lego",
            age="przedszkole",
            style="kawaii",
            format="square",
            pages=30,
            strict=True,
            config=repo_config,
        )
    [message] = error.value.errors
    assert "chronioną nazwę: LEGO (--strict)" in message and "building bricks" in message


def test_generic_rule_in_prompt_only_for_protected_theme(repo_config: AppConfig) -> None:
    _, user = build_prompts(_spec("Grinch na święta"), repo_config)
    assert "Protected names: the theme names Grinch" in user
    assert "mischievous holiday creatures" in user
    assert "Protected names" not in build_prompts(_spec(), repo_config)[1]


# --- Pomysły i metadane -------------------------------------------------------------------


def test_metadata_name_retries_with_feedback(repo_config: AppConfig) -> None:
    bad = llm_ideas_response(12, title="Grinch Christmas Coloring Book")
    good = {
        **llm_ideas_response(12),
        "protected_terms": ["Grinch"],
        "generic_theme": "mischievous holiday creatures",
    }
    provider = FakeTextProvider([bad, good])
    result = IdeaGenerator(provider, repo_config).generate(_spec("Grinch na święta"))
    assert result.attempts == 2
    first, second = provider.calls
    assert "rejected because it used protected names" not in first.user
    assert "rejected because it used protected names: title: Grinch" in second.user
    check = result.ideas.theme_check
    assert check is not None
    assert [(t.name, t.source) for t in check.protected_terms] == [("Grinch", "list")]
    assert check.generic_theme == "mischievous holiday creatures"


def test_metadata_name_twice_is_provider_error(repo_config: AppConfig) -> None:
    bad = llm_ideas_response(12, subtitle="For Grinch fans")
    with pytest.raises(ProviderError, match=r"chroniona nazwa w metadanych \(subtitle: Grinch\)"):
        IdeaGenerator(FakeTextProvider([bad]), repo_config).generate(_spec("Grinch na święta"))


def test_model_term_is_checked_in_metadata(repo_config: AppConfig) -> None:
    response = {
        **llm_ideas_response(12),
        "protected_terms": ["Zorro"],
        "generic_theme": "masked heroes",
        "theme_anchors": ["zorro mask"],
    }
    with pytest.raises(ProviderError, match=r"theme_anchors\[0\]: Zorro"):
        IdeaGenerator(FakeTextProvider([response]), repo_config).generate(_spec("Przygody Zorro"))


def test_idea_with_name_goes_to_end_of_reserve(repo_config: AppConfig) -> None:
    response = llm_ideas_response(12)
    response["pages"][0]["scene"] = "A green Grinch stealing presents"
    result = IdeaGenerator(FakeTextProvider([response]), repo_config).generate(_spec())
    pages = result.ideas.pages
    assert [p.id for p in pages] == [f"idea_{i:02d}" for i in range(1, 13)]
    assert pages[-1].scene == "A green Grinch stealing presents"
    assert any("chroniona nazwa (scene: Grinch)" in w for w in result.warnings)


def test_review_rejects_idea_with_name_without_llm_verdict(repo_config: AppConfig) -> None:
    response = llm_ideas_response(12)  # 10 stron + 2 zapasowe
    response["pages"][-1]["title"] = "Barbie dream house"
    provider = FakeTextProvider([response], routes={"_Review": approve_all})
    generator = IdeaGenerator(provider, repo_config)
    spec = _spec()
    ideas = generator.generate(spec).ideas
    reviewed = IdeaReviewer(provider, repo_config).review(spec, ideas, generator)
    review = reviewed.ideas.review
    assert review is not None
    assert [(r.title, r.reason) for r in review.rejected] == [
        ("Barbie dream house", "chroniona nazwa: Barbie")
    ]
    assert all("Barbie" not in p.title for p in reviewed.ideas.pages)


def test_revision_that_adds_a_name_is_rejected(repo_config: AppConfig) -> None:
    def review(system: str, user: str) -> dict[str, Any]:
        verdict = {
            "verdict": "revise",
            "reason": "dodaj motyw",
            "revised_scene": "A dinosaur building a LEGO castle",
        }
        return review_response(user, idea_01=verdict)

    provider = FakeTextProvider([llm_ideas_response(14)], routes={"_Review": review})
    generator = IdeaGenerator(provider, repo_config)
    ideas = generator.generate(_spec()).ideas
    reviewed = IdeaReviewer(provider, repo_config).review(_spec(), ideas, generator)
    assert reviewed.ideas.review is not None
    assert reviewed.ideas.review.rejected[0].reason == "chroniona nazwa: LEGO"


# --- Prompty obrazu i QA ------------------------------------------------------------------


def test_logo_constraints_only_for_new_books(repo_config: AppConfig) -> None:
    assert FIXED_CONSTRAINTS.endswith("no frame, no logos, no brand marks")
    assert "no logos, no brand marks" in PromptBuilder(_spec(), repo_config).style_block
    old = PromptBuilder(_spec(logo_constraints=False), repo_config)
    assert old.style_block.endswith("no collage, no frame.")
    assert "no logos" in PromptBuilder(_spec(), repo_config).frame_style_block
    assert "no frame" not in PromptBuilder(_spec(), repo_config).frame_style_block


def test_qa_has_protected_character_criterion(repo_config: AppConfig) -> None:
    ideas = IdeaGenerator(FakeTextProvider([llm_ideas_response(12)]), repo_config).generate(_spec())
    issue = {"criterion": "protected_character", "detail": "przypomina Grincha"}
    vision = FakeVisionProvider(lambda png, instructions: {"passed": False, "issues": [issue]})
    checker = QAChecker(vision, _spec(), repo_config, ideas.ideas)
    result, _ = checker.check(b"png", "idea_01")
    assert not result.passed
    assert result.issues[0].criterion == "protected_character"
    assert "- protected_character: the drawing resembles" in vision.calls[0]


# --- CLI ----------------------------------------------------------------------------------


def test_cli_strict_exits_1_without_api_calls(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([*BASE, "--theme", "Grinch na święta", "--strict"]) == ExitCode.VALIDATION_ERROR
    assert "chronioną nazwę: Grinch (--strict)" in capsys.readouterr().err
    assert fake_text_provider.calls == []
    assert not GRINCH_DIR.exists()


def test_cli_protected_theme_generates_generic_book(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_text_provider.responses = [
        {
            **llm_ideas_response(300),
            "protected_terms": ["Grinch"],
            "generic_theme": "mischievous holiday creatures",
        }
    ]
    assert main([*BASE, "--theme", "Grinch na święta"]) == ExitCode.OK
    err = capsys.readouterr().err
    assert (
        "Temat zawiera chronioną nazwę: Grinch. Książka powstanie dla tematu ogólnego: "
        "„mischievous holiday creatures”"
    ) in err
    assert "a QA jest wyłączone" in err  # zalecenie --qa
    assert "Przed publikacją sprawdź tytuł, słowa kluczowe i okładkę" in err
    ideas = json.loads((GRINCH_DIR / "ideas.json").read_text(encoding="utf-8"))
    assert ideas["theme_check"]["protected_terms"] == [{"name": "Grinch", "source": "list"}]
    assert ideas["theme_check"]["mode"] == "generic"
    manifest = json.loads((GRINCH_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["ideas"]["protected_terms"] == ["Grinch"]
    assert manifest["input"]["logo_constraints"] is True
    assert "Temat zawierał chronioną nazwę (Grinch)" in (GRINCH_DIR / "canva.md").read_text(
        encoding="utf-8"
    )
    prompts = json.loads((GRINCH_DIR / "prompts.json").read_text(encoding="utf-8"))
    assert prompts["style_block"].endswith("no logos, no brand marks.")
    assert "Grinch" not in json.dumps(prompts)


def test_cli_character_with_name_exits_1(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    args = [*BASE, "--theme", "Zima", "--character", "a small boy in a Spider-Man costume"]
    assert main(args) == ExitCode.VALIDATION_ERROR
    assert "--character: bohater 1: chroniona nazwa w look: Spider-Man" in capsys.readouterr().err
    assert fake_text_provider.calls == []


def test_cli_own_scene_with_name_exits_1(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    scenes = [{"title": f"Scena {i}", "scene": f"Lis w lesie {i}"} for i in range(1, 25)]
    scenes[2]["scene"] = "Lis buduje zamek z klocków Lego"
    Path("sceny.yaml").write_text(yaml.safe_dump(scenes, allow_unicode=True), encoding="utf-8")
    args = ["generate", "--theme", "Lis", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*args, "--scenes", "sceny.yaml"]) == ExitCode.VALIDATION_ERROR
    assert "--scenes: scena 3: chroniona nazwa w scene: LEGO" in capsys.readouterr().err
    assert fake_text_provider.calls == []


def test_images_refuses_hand_edited_ideas_with_name(capsys: pytest.CaptureFixture[str]) -> None:
    book = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*book, "--pages", "24"]) == ExitCode.OK
    target = Path("output/dinozaury_przedszkole_kawaii_letter")
    path = target / "ideas.json"
    ideas = json.loads(path.read_text(encoding="utf-8"))
    ideas["pages"][1]["scene"] = "A dinosaur with a Paw Patrol badge"
    ideas["book"]["keywords"][0] = "peppa pig coloring"
    path.write_text(json.dumps(ideas), encoding="utf-8")
    capsys.readouterr()
    assert main(["images", str(target)]) == ExitCode.VALIDATION_ERROR
    err = capsys.readouterr().err
    assert "ideas.json: chroniona nazwa: book.keywords[0]: Peppa Pig" in err
    assert "ideas.json: chroniona nazwa: idea_02: scene: Paw Patrol" in err
    assert not (target / "raw").exists() or not any((target / "raw").iterdir())


def test_cover_texts_with_name_exit_1(repo_config: AppConfig) -> None:
    with pytest.raises(DataError):
        check_glyphs(repo_config, "US", "cover", "Barbie Coloring Book\nfor Kids")


def test_old_manifest_keeps_prompts_without_logo_constraints() -> None:
    assert main([*BASE, "--theme", "Zima"]) == ExitCode.OK
    writer = ManifestWriter.load(Path("output/zima_przedszkole_kawaii_letter"))
    assert spec_from_manifest(writer.manifest).logo_constraints
    data = writer.manifest.input.model_dump()
    data.pop("logo_constraints")
    old = type(writer.manifest.input).model_validate(data)
    assert old.logo_constraints is False


def test_spec_decision_without_names(repo_config: AppConfig) -> None:
    assert spec_decision(_spec(), repo_config).mode is None
    assert make_theme_check(spec_decision(_spec(), repo_config), [], "") is None


def test_fake_settings_still_load(config_dir: ConfigDirFactory) -> None:
    assert load_config(config_dir(settings=fake_settings())).protected_names.names


def test_without_review_name_stays_in_reserve_and_images_skips_it(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    response = llm_ideas_response(300)
    response["pages"][0]["scene"] = "A dinosaur hugging a Hello Kitty plush"
    fake_text_provider.responses = [response]
    book = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*book, "--pages", "24", "--no-review-ideas"]) == ExitCode.OK
    target = Path("output/dinozaury_przedszkole_kawaii_letter")
    ideas = json.loads((target / "ideas.json").read_text(encoding="utf-8"))
    assert ideas["pages"][-1]["id"] == "idea_29"  # 24 strony + 5 zapasowych
    assert "Hello Kitty" in ideas["pages"][-1]["scene"]
    assert "chroniona nazwa (scene: Hello Kitty), nie dostanie strony" in capsys.readouterr().err
    assert main(["images", str(target)]) == ExitCode.OK
    assert "Zapasowe pomysły z chronioną nazwą pominięte (FR-21): idea_29." in (
        capsys.readouterr().out
    )
