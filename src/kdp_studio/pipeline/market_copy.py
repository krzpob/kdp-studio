"""FR-29: teksty kopii książki na rynek o innym języku (jedno wywołanie modelu tekstowego).

Tytuł, podtytuł i słowa kluczowe model pisze od nowa, według tych samych zasad co dla nowej
książki (`METADATA_RULES`), a opis KDP i teksty A+ tłumaczy. Wnętrze się nie zmienia, więc
dostaje strony książki i stary tytuł tylko jako obietnicę, którą nowy tytuł ma powtórzyć.
Wszystkie teksty sprawdza kod: chronione nazwy (FR-21), znaki czcionki rynku (FR-19) i zakazane
sformułowania A+ (FR-24).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from kdp_studio.config import AppConfig
from kdp_studio.models import KDP_MAX_KEYWORDS, BookIdeas, BookMetadata, BookSpec
from kdp_studio.pipeline.aplus_models import AplusCopy
from kdp_studio.pipeline.aplus_text import (
    APLUS_RULES,
    alt_description,
    aplus_rule_args,
    apply_limits,
    banner_copies,
    copy_issues,
    with_captions,
)
from kdp_studio.pipeline.fonts import missing_chars
from kdp_studio.pipeline.ideas import (
    DEFAULT_MAX_ATTEMPTS,
    METADATA_RULES,
    _BadResponse,
    _LLMBook,
    checked_metadata,
    metadata_rule_args,
)
from kdp_studio.pipeline.keywords import page_line
from kdp_studio.pipeline.protected import ProtectedNames, book_names, metadata_fields
from kdp_studio.providers.base import ProviderError, TextProvider, Usage

COPY_RULES = """\
You adapt a finished coloring book for another Amazon marketplace. The drawings stay exactly \
the same; only the texts that buyers read change. You return the book metadata and, when asked, \
the texts of its Amazon A+ Content.

- Title, subtitle and keywords: write them from scratch for buyers on {domain}. Never translate \
the original title word for word: write the title a native publisher would give this book there. \
It must promise the same book (theme, motifs, audience), because the pages are the same.
- Description (headline, about, benefits, closing): translate the original texts into \
{language}. Keep their meaning, order and the number of benefits, but make them read naturally \
and fit the new title. Where the original names the book, use the new title.
- A title may promise only what the pages show. If any text mentions a number of pages or \
pictures, it must be {pages}.

"""

APLUS_COPY_RULES = """

A+ texts: translate each given text into {language}, with the same meaning, so that it fits the \
new title. Return one entry per id, with exactly the ids you were given. Where an original names \
the book, use the new title. Use plain text only: no HTML, no Markdown, no emoji. The rules \
below win over a faithful translation: if a translated text would break one, rewrite it.

"""

BANNERS_COPY_RULES = """

The texts banner_*.headline and banner_*.subheadline are drawn in big letters on images, so they \
must stay very short, spaces included: a headline at most {headline} characters, a subheadline at \
most {subheadline}. Shorten or rephrase instead of translating word for word. The program adds \
these texts to the alt texts of the banners (alt.banner_*): translate only the description.
"""

COPY_USER = """\
Audience: {age} ({audience})
Art style: {style}
Words the theme itself needs: {anchors}
{characters}
The {pages} coloring pages of the book, in print order:
{page_list}

Original title (only what the book promises, do not translate it): {title}
Original subtitle (the same): {subtitle}

Original description to translate:
{description}
"""

APLUS_USER = """
Original A+ texts to translate (id: text):
{texts}
"""

NO_APLUS_USER = """
The book has no A+ Content: return an empty list of A+ texts.
"""

FEEDBACK = """
Your previous answer was rejected: {problems}. Correct this and return the whole answer again.
"""


class _LLMAplusText(BaseModel):
    id: str = Field(description="The id of the original text, unchanged.")
    text: str = Field(description="The text in the language of the target marketplace.")


class _LLMMarketCopy(BaseModel):
    book: _LLMBook
    aplus_texts: list[_LLMAplusText] = Field(
        description="One entry per original A+ text; empty when there are none."
    )


# --- Teksty A+ jako płaska lista ------------------------------------------------------------------


def aplus_fields(copy: AplusCopy) -> dict[str, str]:
    """Teksty A+ do tłumaczenia: id (np. `features.1.body`, `alt.header_fan`) → tekst.

    Bez faktów nakładki i zdania na banerze okładki (program składa je z manifestu w języku
    rynku), tekstów banera wydawcy (`aplus.logo_alt`, wspólny dla książek) i tabeli porównawczej
    (w kopii jest pusta). Tekst alternatywny banera z napisami to tu sam opis obrazu: napisy
    dopisuje program (`with_captions()`)."""
    fields: dict[str, str] = {}
    for name in ("header_fan", "header_pages"):
        header = getattr(copy, name)
        if header is not None:
            for part in ("headline", "subheadline", "body"):
                fields[f"{name}.{part}"] = getattr(header, part)
    if copy.overlay_facts is not None:
        fields["overlay_facts.headline"] = copy.overlay_facts.headline
    if copy.features is not None:
        fields["features.headline"] = copy.features.headline
        for i, column in enumerate(copy.features.columns, start=1):
            fields[f"features.{i}.headline"] = column.headline
            fields[f"features.{i}.body"] = column.body
    drawn = dict(banner_copies(copy))
    for name, banner in drawn.items():
        fields[f"{name}.headline"] = banner.headline
        if name != "banner_cover":
            fields[f"{name}.subheadline"] = banner.subheadline
    for key, text in copy.alt.items():
        if key != "logo" and not key.startswith("chart_"):
            fields[f"alt.{key}"] = alt_description(drawn[key], text) if key in drawn else text
    return {key: text.strip() for key, text in fields.items() if text.strip()}


def translated_copy(
    copy: AplusCopy, texts: dict[str, str], facts: Sequence[str], sentence: str = ""
) -> AplusCopy:
    """Teksty A+ o tym samym układzie z tłumaczeniami według id, a faktami i zdaniem na
    banerze okładki (`sentence`) w języku rynku.
    Pole bez tłumaczenia jest puste: tekst w obcym języku byłby gorszy niż jego brak."""
    data = copy.model_copy(deep=True)
    for name in ("header_fan", "header_pages"):
        header = getattr(data, name)
        if header is not None:
            for part in ("headline", "subheadline", "body"):
                setattr(header, part, texts.get(f"{name}.{part}", ""))
    if data.overlay_facts is not None:
        data.overlay_facts.headline = texts.get("overlay_facts.headline", "")
        data.overlay_facts.items = list(facts)
    if data.features is not None:
        data.features.headline = texts.get("features.headline", "")
        for i, column in enumerate(data.features.columns, start=1):
            column.headline = texts.get(f"features.{i}.headline", "")
            column.body = texts.get(f"features.{i}.body", "")
    for name, banner in banner_copies(data):
        banner.headline = texts.get(f"{name}.headline", "")
        if name != "banner_cover":
            banner.subheadline = texts.get(f"{name}.subheadline", "")
        elif banner.subheadline:  # użytkownik mógł usunąć zdanie z banera oryginału
            banner.subheadline = sentence
    data.alt = {key: texts[f"alt.{key}"] for key in copy.alt if texts.get(f"alt.{key}", "").strip()}
    return data


# --- Wywołanie ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MarketCopyTexts:
    book: BookMetadata
    aplus: AplusCopy | None  # None: oryginał nie ma tekstów A+
    usage: Usage
    attempts: int
    warnings: list[str] = field(default_factory=list)


def _description(book: BookMetadata) -> str:
    if book.about is None:  # książka sprzed części opisu (FR-03): sam zwykły tekst
        return f"about: {book.description}"
    lines = [f"headline: {book.headline or ''}", f"about: {book.about}"]
    lines += [f"benefit {i}: {text}" for i, text in enumerate(book.benefits, start=1)]
    lines.append(f"closing: {book.closing or ''}")
    return "\n".join(lines)


def market_copy_prompts(
    spec: BookSpec, config: AppConfig, ideas: BookIdeas, aplus: AplusCopy | None
) -> tuple[str, str]:
    """Prompt systemowy i użytkownika. `spec` z rynkiem docelowym, `ideas` oryginału ze
    stronami w kolejności druku."""
    args = metadata_rule_args(spec, config)
    pages = ideas.pages[: spec.pages]
    system = (COPY_RULES + METADATA_RULES).format(**args, pages=len(pages))
    age, style = config.ages[spec.age], config.styles[spec.style]
    named = [f"{c.name} ({c.look})" for c in spec.characters if c.name]
    user = COPY_USER.format(
        age=age.name,
        audience=args["audience"],
        style=style.name,
        anchors=", ".join(ideas.theme_anchors) or "none",
        characters=f"Characters of the book, keep their names: {'; '.join(named)}\n"
        if named
        else "",
        pages=len(pages),
        page_list="\n".join(page_line(i, idea) for i, idea in enumerate(pages, start=1)),
        title=ideas.book.title,
        subtitle=ideas.book.subtitle or "none",
        description=_description(ideas.book),
    )
    fields = {} if aplus is None else aplus_fields(aplus)
    if not fields:
        return system, user + NO_APLUS_USER
    market = config.markets.markets[spec.market]
    texts = config.markets.aplus_for(market.locale)
    system += APLUS_COPY_RULES.format(language=market.language) + APLUS_RULES.format(
        **aplus_rule_args(config.settings.aplus.limits, None if texts is None else texts.banned)
    )
    if aplus is not None and banner_copies(aplus):
        sizes = config.settings.aplus.banners.limits
        system += BANNERS_COPY_RULES.format(**sizes.model_dump())
    listed = "\n".join(f"{key}: {text}" for key, text in fields.items())
    return system, user + APLUS_USER.format(texts=listed)


@dataclass
class MarketCopyWriter:
    """Teksty kopii: jedno wywołanie, po złej odpowiedzi jedno ponowienie."""

    provider: TextProvider
    config: AppConfig  # konfiguracja dla rynku docelowego (`for_market()`: czcionki napisów)
    back_text: bool = False  # opis jest też rysowany na tyle okładki

    def write(
        self,
        spec: BookSpec,
        ideas: BookIdeas,
        aplus: AplusCopy | None,
        facts: Sequence[str],
        sentence: str = "",
    ) -> MarketCopyTexts:
        """Chroniona nazwa, znak spoza czcionki i niepoprawne metadane po ponowieniu to
        `ProviderError`; mniej słów kluczowych, brak tłumaczenia pola A+ i zakazane
        sformułowanie to po ponowieniu ostrzeżenia."""
        system, user = market_copy_prompts(spec, self.config, ideas, aplus)
        settings = self.config.settings.aplus
        wanted = {} if aplus is None else aplus_fields(aplus)
        names = book_names(self.config, spec, ideas.theme_check).names
        usage = Usage()
        feedback = problem = ""
        usable: MarketCopyTexts | None = None  # wystarczająca odpowiedź, gdyby druga była gorsza
        attempt = 0
        for attempt in range(1, DEFAULT_MAX_ATTEMPTS + 1):
            last = attempt == DEFAULT_MAX_ATTEMPTS
            try:
                raw, call = self.provider.complete_json(system, user + feedback, _LLMMarketCopy)
            except ProviderError:
                if usable is None:
                    raise
                break
            usage += call
            try:
                book, warnings = checked_metadata(spec, self.config, raw.book, last, call)
            except _BadResponse as e:
                problem = str(e)
                feedback = FEEDBACK.format(problems=problem)
                continue
            texts = {t.id.strip(): t.text.strip() for t in raw.aplus_texts if t.text.strip()}
            copy = None if aplus is None else translated_copy(aplus, texts, facts, sentence)
            if hard := self._hard_problems(names, book, copy):
                problem = "; ".join(hard)
                feedback = FEEDBACK.format(problems=problem)
                continue
            soft = self._soft_problems(spec, book, copy, [k for k in wanted if k not in texts])
            if copy is not None:
                copy, clipped = apply_limits(copy, settings.limits, settings.banners.limits)
                copy = with_captions(copy, settings.limits)
                warnings = [*warnings, *clipped]
            result = MarketCopyTexts(book, copy, usage, attempt, [*warnings, *soft])
            if not soft:
                return result
            if usable is None or len(result.warnings) <= len(usable.warnings):
                usable = result
            feedback = FEEDBACK.format(problems="; ".join(soft))
        if usable is None:
            raise ProviderError(
                f"nie udało się przygotować tekstów na rynek {spec.market} w "
                f"{DEFAULT_MAX_ATTEMPTS} próbach: {problem}"
            )
        return MarketCopyTexts(usable.book, usable.aplus, usage, attempt, usable.warnings)

    def _hard_problems(
        self, names: ProtectedNames, book: BookMetadata, copy: AplusCopy | None
    ) -> list[str]:
        """Z tym kopia nie może powstać: chronione nazwy i znaki, których nie da się narysować."""
        fields = metadata_fields(book)
        if copy is not None:
            fields += list(aplus_fields(copy).items())
        problems = [f"chroniona nazwa: {p}" for p in names.problems(fields)]
        drawn = [("title", book.title), ("subtitle", book.subtitle)]
        if self.back_text:
            drawn.append(("description", book.description))
        if copy is not None:
            for name, banner in banner_copies(copy):
                drawn += [
                    (f"{name}.headline", banner.headline),
                    (f"{name}.subheadline", banner.subheadline),
                ]
        settings = self.config.settings
        fonts = {settings.cover.title_font_path, settings.belongs_to_page.font_path}
        for label, text in drawn:
            missing = "".join(dict.fromkeys(c for font in fonts for c in missing_chars(font, text)))
            if missing:
                problems.append(f"{label}: czcionka nie ma znaków: {missing}")
        return problems

    def _soft_problems(
        self, spec: BookSpec, book: BookMetadata, copy: AplusCopy | None, missing: list[str]
    ) -> list[str]:
        problems = []
        if len(book.keywords) < KDP_MAX_KEYWORDS:
            problems.append(
                f"model zwrócił {len(book.keywords)} słów kluczowych zamiast {KDP_MAX_KEYWORDS}"
            )
        if missing:
            problems.append(f"teksty A+ bez tłumaczenia: {', '.join(missing)}")
        if copy is not None:
            sizes = self.config.settings.aplus.banners.limits
            for name, banner in banner_copies(copy):
                lines = [(banner.headline, sizes.headline)]
                if name != "banner_cover":
                    lines.append((banner.subheadline, sizes.subheadline))
                problems += [
                    f"{name}: „{line}” ma {len(line)} znaków (do {limit})"
                    for line, limit in lines
                    if len(line) > limit
                ]
            market = self.config.markets.markets[spec.market]
            texts = self.config.markets.aplus_for(market.locale)
            overlay = copy.overlay_facts
            if overlay is not None:  # fakty wstawia program, nie model
                overlay = overlay.model_copy(update={"items": []})
            model_part = copy.model_copy(update={"overlay_facts": overlay})
            issues = copy_issues(model_part, None if texts is None else texts.banned)
            problems += [f"teksty A+: {issue}" for issue in issues]
        return problems
