"""FR-03: `kdp-studio keywords`, nowe słowa kluczowe istniejącej (także opublikowanej) książki."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.pipeline.keywords import KeywordWriter, keywords_prompts
from kdp_studio.providers.base import ProviderError
from kdp_studio.providers.fake import FakeTextProvider
from tests.conftest import keyword_entries, llm_ideas_response
from tests.test_cli import fake_text_provider  # noqa: F401  (autouse: fałszywi dostawcy)

IDEAS = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
BOOK = Path("output/dinozaury_przedszkole_kawaii_letter")

SEARCH_SET: list[Any] = [
    {"phrase": "dinosaur coloring book for boys", "role": "audience", "motifs": []},
    {"phrase": "coloring book for kids ages 2-4", "role": "audience", "motifs": []},
    {"phrase": "toddler coloring book", "role": "audience", "motifs": []},
    {"phrase": "birthday gifts for kids who love dinosaurs", "role": "occasion", "motifs": []},
    {"phrase": "cute dinosaur coloring pages", "role": "theme", "motifs": ["dinosaur"]},
    {"phrase": "dinosaur meadow coloring book", "role": "theme", "motifs": ["meadow"]},
    {"phrase": "volcano coloring book", "role": "theme", "motifs": ["volcano"]},
]


def _ideas_file() -> dict[str, Any]:
    data = json.loads((BOOK / "ideas.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _book_ideas(repo_config: AppConfig) -> tuple[BookSpec, BookIdeas]:
    data = llm_ideas_response(12)
    pages = [{**page, "id": f"idea_{i:02d}"} for i, page in enumerate(data["pages"], start=1)]
    book = {**data["book"], "keywords": ["old one", "magical dino friends"]}
    ideas = BookIdeas.model_validate({"book": book, "pages": pages})
    spec = BookSpec(
        theme="Dinozaury",
        age="przedszkole",
        style="kawaii",
        format="letter",
        pages=10,
        front_matter_pages=2,
    )
    return spec, ideas


def test_prompt_keeps_title_and_subtitle_and_lists_pages(repo_config: AppConfig) -> None:
    spec, ideas = _book_ideas(repo_config)
    system, user = keywords_prompts(spec, repo_config, ideas)
    assert "Its title and subtitle are fixed" in system
    assert "A keyword is not a description of the book" in system  # te same zasady co FR-03
    assert 'only "cute", "kawaii"' in system  # przymiotniki ze stylu
    assert "amazon.com" in system
    assert f"Title: {ideas.book.title}" in user and f"Subtitle: {ideas.book.subtitle}" in user
    assert "The 10 pages of the book:\n1. " in user
    assert ideas.pages[10].scene not in user  # zapas to nie strony
    assert "- magical dino friends" in user


def test_writer_returns_plan_spelling_and_warnings(repo_config: AppConfig) -> None:
    spec, ideas = _book_ideas(repo_config)
    spec = spec.model_copy(update={"market": "UK"})
    phrases = [
        *SEARCH_SET[:6],
        {"phrase": "rocket coloring book", "role": "theme", "motifs": ["rocket"]},
    ]
    phrases[0] = {**phrases[0], "phrase": "dinosaur coloring book for boys"}
    text = FakeTextProvider(responses=[{"keywords": phrases}])
    result = KeywordWriter(text, repo_config).write(spec, ideas)
    assert result.book.title == ideas.book.title and result.book.about == ideas.book.about
    assert result.book.keywords[0] == "dinosaur colouring book for boys"  # pisownia UK
    assert result.book.keyword_plan[0].phrase == "dinosaur colouring book for boys"
    assert len(text.calls) == 1
    assert any(
        "w słowach kluczowych: dinosaur coloring book for boys → dinosaur colouring book" in w
        for w in result.warnings
    )
    assert any(
        "„rocket colouring book” (motyw „rocket” na 0 z 10 stron" in w for w in result.warnings
    )


def test_writer_retries_once_when_keywords_are_missing(repo_config: AppConfig) -> None:
    spec, ideas = _book_ideas(repo_config)
    text = FakeTextProvider(responses=[{"keywords": SEARCH_SET[:3]}, {"keywords": SEARCH_SET[:5]}])
    result = KeywordWriter(text, repo_config).write(spec, ideas)
    assert len(text.calls) == 2
    assert len(result.book.keywords) == 5
    assert "model zwrócił 5 słów kluczowych zamiast 7" in result.warnings
    with pytest.raises(ProviderError):
        KeywordWriter(FakeTextProvider(responses=[{"keywords": []}]), repo_config).write(
            spec, ideas
        )


def test_keywords_command_lists_pages_in_print_order(
    fake_text_provider: FakeTextProvider,  # noqa: F811
) -> None:
    """Po grafikach o stronach decyduje manifest: QA mogła dać stronie pomysł z zapasu."""
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    manifest = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    reserve = _ideas_file()["pages"][3]
    manifest["pages"][0].update(idea_id=reserve["id"], status="raw_ok", raw_sha256="0" * 64)
    (BOOK / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    fake_text_provider.routes["_LLMKeywords"] = {"keywords": keyword_entries(SEARCH_SET)}

    assert main(["keywords", str(BOOK)]) == ExitCode.OK

    user = next(c.user for c in fake_text_provider.calls if c.schema.__name__ == "_LLMKeywords")
    assert f"The 3 pages of the book:\n1. {reserve['title']}: {reserve['scene']}" in user


def test_keywords_command_replaces_only_the_keywords(
    fake_text_provider: FakeTextProvider,  # noqa: F811
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main([*IDEAS, "--pages", "3"]) == ExitCode.OK
    before = _ideas_file()
    cost_before = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))["cost_usd"]
    fake_text_provider.routes["_LLMKeywords"] = {"keywords": keyword_entries(SEARCH_SET)}
    capsys.readouterr()

    assert main(["keywords", str(BOOK)]) == ExitCode.OK

    out = capsys.readouterr().out
    assert "  1. dinosaur coloring book for boys" in out
    assert "  7. volcano coloring book" in out
    after = _ideas_file()
    for key in ("title", "subtitle", "about", "headline", "benefits", "closing"):
        assert after["book"][key] == before["book"][key]
    assert after["book"]["keywords"][4] == "cute dinosaur coloring pages"
    assert after["book"]["keyword_plan"][4]["motifs"] == ["dinosaur"]
    assert after["keyword_history"][0]["keywords"] == before["book"]["keywords"]
    assert after["pages"] == before["pages"]
    manifest = json.loads((BOOK / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["cost_usd"] > cost_before


def test_keywords_command_needs_a_book() -> None:
    assert main(["keywords", "output/nie_ma"]) == ExitCode.VALIDATION_ERROR
