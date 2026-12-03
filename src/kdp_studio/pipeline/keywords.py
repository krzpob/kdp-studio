"""Nowe słowa kluczowe istniejącej książki (FR-03, `kdp-studio keywords`).

Po publikacji KDP pozwala zmienić słowa kluczowe, ale nie tytuł ani podtytuł, więc model
dostaje je jako stałe i pisze tylko słowa kluczowe, według tych samych zasad co dla nowej
książki (`KEYWORD_RULES`): zapytania kupujących, przymiotniki tylko ze stylu, motywy, które
strony naprawdę pokazują. Jedno wywołanie modelu tekstu, bez grafik.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from pydantic import BaseModel

from kdp_studio.config import AppConfig
from kdp_studio.models import KDP_MAX_KEYWORDS, BookIdeas, BookMetadata, BookSpec, PageIdea
from kdp_studio.pipeline.ideas import (
    KEYWORD_RULES,
    _LLMKeyword,
    apply_spelling,
    keyword_issues,
    keyword_plan,
    keyword_support,
    metadata_rule_args,
)
from kdp_studio.providers.base import ProviderError, TextProvider, Usage

KEYWORDS_SYSTEM = (
    """\
You write the Amazon KDP search keywords for a coloring book. Its title and subtitle are fixed \
(the book may already be published), so the keywords must carry what they leave out.
- The book is sold on {domain} ({locale}). Write the keywords in {language}, with its spelling \
and the words that buyers there type when they search.
- Call the book a "{coloring_book}" (exactly this word, not another spelling or synonym).
- Descriptive adjectives in the keywords: {style_words}
"""
    + KEYWORD_RULES
)

KEYWORDS_USER = """\
Title: {title}
Subtitle: {subtitle}
Audience: {audience}
Words the theme itself needs: {anchors}

The {pages} pages of the book:
{page_list}

Current keywords, to be replaced (keep one only if it already follows the rules):
{current}

Return exactly {max_keywords} keywords.
"""


class _LLMKeywords(BaseModel):
    keywords: list[_LLMKeyword]


@dataclass
class KeywordsResult:
    book: BookMetadata  # metadane z nowymi słowami kluczowymi i ich planem
    usage: Usage
    warnings: list[str] = field(default_factory=list)


def _page_line(number: int, idea: PageIdea) -> str:
    elements = f" (elements: {', '.join(idea.elements)})" if idea.elements else ""
    return f"{number}. {idea.title}: {idea.scene}{elements}"


def keywords_prompts(spec: BookSpec, config: AppConfig, ideas: BookIdeas) -> tuple[str, str]:
    """Prompt systemowy i użytkownika; `ideas.pages` w kolejności stron książki."""
    args = metadata_rule_args(spec, config)
    pages = ideas.pages[: spec.pages]
    user = KEYWORDS_USER.format(
        title=ideas.book.title,
        subtitle=ideas.book.subtitle,
        audience=args["audience"],
        anchors=", ".join(ideas.theme_anchors) or "none",
        pages=len(pages),
        page_list="\n".join(_page_line(i, idea) for i, idea in enumerate(pages, start=1)),
        current="\n".join(f"- {k}" for k in ideas.book.keywords) or "none",
        max_keywords=KDP_MAX_KEYWORDS,
    )
    return KEYWORDS_SYSTEM.format(**args), user


class KeywordWriter:
    def __init__(self, provider: TextProvider, config: AppConfig) -> None:
        self.provider = provider
        self.config = config

    def write(self, spec: BookSpec, ideas: BookIdeas) -> KeywordsResult:
        """Nowe słowa kluczowe; za mało fraz to jedna ponowna próba, potem `ProviderError`.

        Tytuł, podtytuł i opis zostają bez zmian. Pisownia rynku jest poprawiana w kodzie, a
        słowa, które nic nie dodają albo obiecują motyw, którego strony nie pokazują, dają
        tylko ostrzeżenia, jak przy nowej książce.
        """
        system, user = keywords_prompts(spec, self.config, ideas)
        usage = Usage()
        keywords: list[str] = []
        for attempt in range(2):
            raw, call = self.provider.complete_json(system, user, _LLMKeywords)
            usage = usage + call
            keywords, plan = keyword_plan(raw.keywords)
            if len(keywords) == KDP_MAX_KEYWORDS or attempt == 1:
                break
        if not keywords:
            raise ProviderError("model nie zwrócił słów kluczowych", fatal=False)

        warnings: list[str] = []
        if len(keywords) < KDP_MAX_KEYWORDS:
            warnings.append(
                f"model zwrócił {len(keywords)} słów kluczowych zamiast {KDP_MAX_KEYWORDS}"
            )
        # Pisownia rynku tylko w słowach kluczowych: tytułu, podtytułu i opisu (opublikowanej)
        # książki program nie zmienia.
        spelling = self.config.markets.markets[spec.market].spelling
        only_keywords = BookMetadata(
            title="-", subtitle="", description="-", keywords=keywords, keyword_plan=plan
        )
        fixed, _ = apply_spelling(only_keywords, spelling)
        changed = [f"{a} → {b}" for a, b in zip(keywords, fixed.keywords, strict=False) if a != b]
        if changed:
            warnings.append(
                f"pisownia rynku {spec.market} w słowach kluczowych: {', '.join(changed)}"
            )
        book = ideas.book.model_copy(
            update={"keywords": fixed.keywords, "keyword_plan": fixed.keyword_plan}
        )
        if issues := keyword_issues(book):
            warnings.append("słowa kluczowe nic nie dodają: " + ", ".join(issues))
        if issues := keyword_support(ideas.model_copy(update={"book": book}), spec.pages):
            warnings.append(
                "słowa kluczowe obiecują motyw, którego strony nie pokazują: " + ", ".join(issues)
            )
        return KeywordsResult(book=book, usage=usage, warnings=warnings)
