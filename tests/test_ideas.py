from __future__ import annotations

from typing import Any

import pytest

from kdp_studio.config import AppConfig
from kdp_studio.models import BookMetadata, BookSpec
from kdp_studio.pipeline.ideas import (
    IdeaGenerator,
    build_prompts,
    keyword_issues,
    keyword_support,
    reserve_count,
    style_words_rule,
)
from kdp_studio.providers.base import ProviderError, Usage
from kdp_studio.providers.fake import FakeTextProvider
from tests.conftest import llm_ideas_response


def _spec(pages: int = 10, **overrides: Any) -> BookSpec:
    data: dict[str, Any] = {
        "theme": "Dinozaury",
        "age": "przedszkole",
        "style": "kawaii",
        "format": "square",
        "pages": pages,
        "front_matter_pages": 2,
        **overrides,
    }
    return BookSpec(**data)


def _generate(config: AppConfig, *responses: Any, pages: int = 10) -> Any:
    provider = FakeTextProvider(list(responses))
    return IdeaGenerator(provider, config).generate(_spec(pages)), provider


@pytest.mark.parametrize(("pages", "ratio", "expected"), [(30, 0.2, 6), (10, 0.2, 2), (1, 0.2, 1)])
def test_reserve_count(pages: int, ratio: float, expected: int) -> None:
    assert reserve_count(pages, ratio) == expected


# --- Prompt --------------------------------------------------------------------------


def test_prompt_contains_profiles_and_count(repo_config: AppConfig) -> None:
    system, user = build_prompts(_spec(30), repo_config)
    age = repo_config.ages["przedszkole"]
    assert "Dinozaury" in user
    assert age.prompt_fragment in user
    assert age.subjects in user
    assert repo_config.styles["kawaii"].prompt_fragment in user
    assert repo_config.formats["square"].composition_hint in user
    assert "exactly 36 page ideas (30 pages plus 6 reserve" in user
    assert "The printed book has 30 coloring pages" in user
    assert "it must be 30" in user
    assert "copyrighted or trademarked characters" in system
    assert "in English" in system
    assert "Vary the book as a whole" in system
    assert "scenes with several characters: not required" in user  # przedszkole


@pytest.mark.parametrize(
    ("market", "language", "word", "audience"),
    [
        ("US", "American English", "Coloring Book", "for Kids Ages 3–5"),
        ("UK", "British English", "Colouring Book", "for Kids Ages 3–5"),
        ("DE", "German", "Malbuch", "für Kinder von 3 bis 5 Jahren"),
    ],
)
def test_prompt_uses_the_market_language(
    repo_config: AppConfig, market: str, language: str, word: str, audience: str
) -> None:
    system, _ = build_prompts(_spec(market=market), repo_config)
    domain = repo_config.markets.markets[market].domain
    assert f"sold on {domain}" in system
    assert f"keywords in {language}," in system
    assert f'Call the book a "{word}"' in system
    assert f'written exactly as "{audience}"' in system
    adults, _ = build_prompts(_spec(market=market, age="dorosli", style="mandala"), repo_config)
    assert repo_config.markets.markets[market].terms.adults in adults


def test_prompt_follows_format(repo_config: AppConfig) -> None:
    _, user = build_prompts(_spec(format="letter"), repo_config)
    assert repo_config.formats["letter"].composition_hint in user


# --- Wynik ---------------------------------------------------------------------------


def test_exact_count(repo_config: AppConfig) -> None:
    result, provider = _generate(repo_config, llm_ideas_response(12))
    ideas = result.ideas
    assert [p.id for p in ideas.pages] == [f"idea_{i:02d}" for i in range(1, 13)]
    assert ideas.pages[0].scene == "A friendly dinosaur number 1 standing in a meadow"
    assert ideas.book.title == "Dino Friends"
    assert result.warnings == []
    assert result.attempts == 1
    assert result.usage == Usage(input_tokens=100, output_tokens=50)
    assert len(provider.calls) == 1


def test_surplus_is_trimmed(repo_config: AppConfig) -> None:
    result, _ = _generate(repo_config, llm_ideas_response(20))
    assert len(result.ideas.pages) == 12


def test_smaller_reserve_is_a_warning(repo_config: AppConfig) -> None:
    result, provider = _generate(repo_config, llm_ideas_response(11))
    assert len(result.ideas.pages) == 11
    assert result.warnings == [
        "model zwrócił 11 unikalnych pomysłów zamiast 12; zapas na odrzucone strony to 1"
    ]
    assert len(provider.calls) == 1


def test_too_few_ideas_retries(repo_config: AppConfig) -> None:
    result, provider = _generate(repo_config, llm_ideas_response(5), llm_ideas_response(12))
    assert result.attempts == 2
    assert len(result.ideas.pages) == 12
    assert len(provider.calls) == 2
    assert result.usage == Usage(input_tokens=200, output_tokens=100)


def test_too_few_ideas_after_all_attempts(repo_config: AppConfig) -> None:
    with pytest.raises(ProviderError, match="5 unikalnych pomysłów zamiast co najmniej 10"):
        _generate(repo_config, llm_ideas_response(5))


def test_duplicates_are_removed(repo_config: AppConfig) -> None:
    response = llm_ideas_response(15)
    pages = response["pages"]
    pages[3]["title"] = "  dinosaur 1!"  # ten sam tytuł co strona 1
    pages[5]["scene"] = pages[4]["scene"].upper()  # ta sama scena co strona 5
    pages[7]["scene"] = "   "  # pusta scena
    result, _ = _generate(repo_config, response)
    titles = [p.title for p in result.ideas.pages]
    assert titles == [f"Dinosaur {i}" for i in (1, 2, 3, 5, 7, 9, 10, 11, 12, 13, 14, 15)]
    assert [p.id for p in result.ideas.pages][-1] == "idea_12"


def test_keywords_are_deduplicated_and_capped(repo_config: AppConfig) -> None:
    keywords = ["Dinosaurs", "dinosaurs ", "", *[f"kw {i}" for i in range(10)]]
    result, _ = _generate(repo_config, llm_ideas_response(12, keywords=keywords))
    assert result.ideas.book.keywords == [
        "Dinosaurs",
        "kw 0",
        "kw 1",
        "kw 2",
        "kw 3",
        "kw 4",
        "kw 5",
    ]


def test_invalid_metadata_retries(repo_config: AppConfig) -> None:
    result, provider = _generate(
        repo_config, llm_ideas_response(12, title="  "), llm_ideas_response(12)
    )
    assert result.attempts == 2
    assert len(provider.calls) == 2
    assert result.ideas.book.title == "Dino Friends"


def test_invalid_metadata_after_all_attempts(repo_config: AppConfig) -> None:
    with pytest.raises(ProviderError, match=r"niepoprawne metadane książki \(title\)"):
        _generate(repo_config, llm_ideas_response(12, title=""))


def test_elements_are_cleaned(repo_config: AppConfig) -> None:
    response = llm_ideas_response(12)
    response["pages"][0]["elements"] = ["Tree", "tree", " ", "rock"]
    result, _ = _generate(repo_config, response)
    assert result.ideas.pages[0].elements == ["Tree", "rock"]


# --- Tytuł, podtytuł i słowa kluczowe -------------------------------------------------


def test_prompt_plans_title_subtitle_and_keywords(repo_config: AppConfig) -> None:
    system, _ = build_prompts(_spec(), repo_config)
    assert "Amazon search weighs the title and subtitle most" in system
    assert "printed on the front cover" in system
    assert 'no lists of audiences or words separated by "|"' in system
    assert "never more than 200 characters" in system
    assert "exactly 7 search phrases" in system
    assert '"kids ages 5-8"' in system


def test_prompt_asks_for_search_queries_that_match_the_pages(repo_config: AppConfig) -> None:
    """Słowa kluczowe to zapytania kupujących, nie opis (2.12.2026: „magical equine friends”,
    „bold simple outlines” w prawdziwych książkach), a słowo tematu musi pasować do stron."""
    system, _ = build_prompts(_spec(), repo_config)
    assert "A keyword is not a description of the book" in system
    assert '"magical equine friends"' in system and '"stocking stuffers for kids"' in system
    assert '"christmas gifts for kids who love trucks"' in system
    assert "never one that is missing or only in the background" in system


def test_descriptive_keyword_words_come_from_the_style(repo_config: AppConfig) -> None:
    """Przymiotniki w podtytule i słowach kluczowych tylko ze stylu (cute przy kawaii)."""
    system, _ = build_prompts(_spec(), repo_config)
    style = repo_config.styles[_spec().style]
    assert style.adjectives
    assert style_words_rule(style.adjectives) in system
    assert style_words_rule(["cute", "cozy"]).startswith('only "cute", "cozy", the words')
    assert style_words_rule([]) == "none (this style has no search words for its look)."
    assert "- Descriptive adjectives in the subtitle and keywords: only" in system


def test_every_style_lists_its_descriptive_keyword_words(repo_config: AppConfig) -> None:
    # Kreskówka i realistyczny: żaden przymiotnik nie opisuje ich wyglądu tak, jak szukają ludzie.
    assert repo_config.styles["cartoon"].adjectives == []
    assert repo_config.styles["realistic"].adjectives == []
    assert "zentangle" not in repo_config.styles["zentangle"].adjectives  # znak towarowy
    for key in ("kawaii", "chibi", "cozy"):
        assert "cute" in repo_config.styles[key].adjectives


def _with_plan(*plan: dict[str, Any]) -> dict[str, Any]:
    return llm_ideas_response(12, keywords=list(plan))


def test_keyword_plan_is_kept_with_the_phrases(repo_config: AppConfig) -> None:
    result, _ = _generate(
        repo_config,
        _with_plan(
            {"phrase": "T-Rex coloring pages", "role": "theme", "motifs": ["Dinosaur"]},
            {"phrase": "t-rex coloring pages ", "role": "occasion", "motifs": []},
            {"phrase": "birthday gift for kids", "role": "occasion", "motifs": ["cake"]},
        ),
    )
    book = result.ideas.book
    assert book.keywords == ["T-Rex coloring pages", "birthday gift for kids"]
    assert [(k.phrase, k.role, k.motifs) for k in book.keyword_plan] == [
        ("T-Rex coloring pages", "theme", ["dinosaur"]),  # pierwsze wystąpienie, małe litery
        ("birthday gift for kids", "occasion", []),  # motywy tylko przy słowie tematu
    ]


def test_keyword_support_checks_theme_motifs_against_the_book_pages(
    repo_config: AppConfig,
) -> None:
    result, _ = _generate(
        repo_config,
        _with_plan(
            {"phrase": "dinosaur coloring book", "role": "theme", "motifs": ["dinosaurs"]},
            {"phrase": "rock collecting kids", "role": "theme", "motifs": ["rock3"]},
            {"phrase": "cute rocks", "role": "theme", "motifs": ["rock3", "rock4"]},
            {"phrase": "meadow dinosaur", "role": "theme", "motifs": ["dinosaur meadow"]},
            {"phrase": "dinosaur rocks", "role": "theme", "motifs": ["dinosaur rock5"]},
            {"phrase": "volcano coloring pages", "role": "theme", "motifs": ["volcano"]},
            {"phrase": "prehistoric fun", "role": "theme", "motifs": []},
            {"phrase": "kids ages 2-5", "role": "audience", "motifs": []},
        ),
    )
    ideas = result.ideas.model_copy(update={"theme_anchors": ["volcano"]})
    assert keyword_support(ideas, 10) == [
        "„rock collecting kids” (motyw „rock3” na 1 z 10 stron, najmniej 2)",
        "„dinosaur rocks” (motyw „dinosaur rock5” na 1 z 10 stron, najmniej 2)",
        "„prehistoric fun” (słowo tematu bez motywu)",
    ]
    # Słowo poprawione ręcznie w ideas.json nie ma już planu, więc go nie sprawdzamy.
    edited = ideas.book.model_copy(update={"keywords": ["rock hunting"]})
    assert keyword_support(ideas.model_copy(update={"book": edited}), 10) == []


def test_keyword_support_ignores_old_books_without_a_plan(repo_config: AppConfig) -> None:
    result, _ = _generate(repo_config, llm_ideas_response(12))
    old = result.ideas.book.model_copy(update={"keyword_plan": []})
    assert keyword_support(result.ideas.model_copy(update={"book": old}), 10) == []


def test_too_long_title_and_subtitle_retries(repo_config: AppConfig) -> None:
    long = llm_ideas_response(12, subtitle="x" * 190)
    result, provider = _generate(repo_config, long, llm_ideas_response(12))
    assert result.attempts == 2 and len(provider.calls) == 2


def test_too_long_title_and_subtitle_after_all_attempts(repo_config: AppConfig) -> None:
    long = llm_ideas_response(12, subtitle="x" * 190)
    with pytest.raises(ProviderError, match="najwyżej 200"):
        _generate(repo_config, long, long)


def test_keyword_issues() -> None:
    book = BookMetadata(
        title="Dino Friends",
        subtitle="A Coloring Book for Kids Ages 3–5",
        description="Opis.",
        keywords=[
            "kids ages 2-5",  # dodaje 2
            "coloring books for kids",  # tylko słowa z tytułu i podtytułu
            "dinosaur gift",
            "Dinosaur Gifts",  # wariant: wielkość liter i liczba mnoga
            "gift dinosaur",  # wariant: kolejność słów
        ],
    )
    assert keyword_issues(book) == [
        "„coloring books for kids” (same słowa z tytułu i podtytułu)",
        "„Dinosaur Gifts” (wariant innego słowa kluczowego)",
        "„gift dinosaur” (wariant innego słowa kluczowego)",
    ]


def test_metadata_warnings_keep_the_keywords(repo_config: AppConfig) -> None:
    response = llm_ideas_response(
        12,
        subtitle="Cute Dinosaurs " + "and Friends " * 7,
        keywords=["dino friends", "preschool dinosaurs"],
    )
    result, _ = _generate(repo_config, response)
    assert result.ideas.book.keywords == ["dino friends", "preschool dinosaurs"]
    warnings = " | ".join(result.warnings)
    assert "„dino friends” (same słowa z tytułu i podtytułu)" in warnings
    assert "podtytuł nie podaje odbiorców („for Kids Ages 3–5”)" in warnings
    assert "na okładce może być nieczytelny" in warnings


def test_subtitle_with_the_audience_has_no_warnings(repo_config: AppConfig) -> None:
    response = llm_ideas_response(12, subtitle="Big Dinosaurs for Kids Ages 3-5")
    result, _ = _generate(repo_config, response)
    assert result.warnings == []


# --- Opis do KDP ----------------------------------------------------------------------


def test_prompt_describes_the_description_parts(repo_config: AppConfig) -> None:
    system, _ = build_prompts(_spec(), repo_config)
    assert "the program builds it from your parts" in system
    assert "use only <b>, <i> and <u>" in system
    assert "no requests for reviews" in " ".join(system.split())


def test_bad_html_in_description_retries(repo_config: AppConfig) -> None:
    bad = llm_ideas_response(12, about='See <a href="x">this</a> book.')
    result, provider = _generate(repo_config, bad, llm_ideas_response(12))
    assert result.attempts == 2 and len(provider.calls) == 2
    assert result.warnings == []


def test_bad_html_after_all_attempts_is_cleaned(repo_config: AppConfig) -> None:
    bad = llm_ideas_response(12, about='See <a href="x">this</a> & <b>more</b>.')
    result, _ = _generate(repo_config, bad, bad)
    book = result.ideas.book
    assert book.about == "See this &amp; <b>more</b>."
    assert book.description.endswith("See this & more.")
    assert any(
        "usunięty niedozwolony HTML (niedozwolony znacznik <a>" in w for w in result.warnings
    )


def test_too_long_description_retries(repo_config: AppConfig) -> None:
    long = llm_ideas_response(12, about="x" * 3600)
    result, _ = _generate(repo_config, long, llm_ideas_response(12))
    assert result.attempts == 2


def test_description_sales_words_are_a_warning(repo_config: AppConfig) -> None:
    response = llm_ideas_response(12, closing="Buy now and leave a review!")
    result, _ = _generate(repo_config, response)
    assert any("buy now, review" in w for w in result.warnings)
