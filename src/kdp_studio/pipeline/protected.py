"""FR-21: chronione postacie, marki i produkty.

Temat z chronioną nazwą („Lego”, „Grinch na święta”) to tylko inspiracja dla tematu ogólnego.
Model dostaje to jako regułę, ale pilnuje kod: nazwy z `config/protected_names.yaml` i nazwy,
które model sam wskazał w temacie (`protected_terms`), nie mogą trafić do metadanych, pomysłów,
promptów obrazu ani tekstów okładki. Dopasowanie: całe słowa po tym samym składaniu znaków co
nazwy katalogów (`slugify`), plus odmiany z `forms`, więc „Lego” nie łapie „legowiska”.

Wyjątek `public_domain` (dopisuje go użytkownik) pozwala zbudować książkę wokół postaci
z domeny publicznej, ale tylko na rynkach i w stylach z wpisu; imiona mogą wtedy stać wyłącznie
w tytułach stron.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from kdp_studio.config import AppConfig, ProtectedName
from kdp_studio.models import BookIdeas, BookMetadata, BookSpec, PageIdea, ProtectedTerm, ThemeCheck
from kdp_studio.pipeline.output import name_key

Source = Literal["list", "model"]


@dataclass(frozen=True)
class Hit:
    """Trafienie: nazwa (z listy albo od modelu) i pisownia, która ją wskazała."""

    name: str
    form: str
    source: Source
    entry: ProtectedName | None = field(default=None, compare=False, repr=False)

    @property
    def generic(self) -> str | None:
        return None if self.entry is None else self.entry.generic

    def __str__(self) -> str:
        if name_key(self.form) == name_key(self.name):
            return self.name
        return f"{self.form} ({self.name})"


@dataclass(frozen=True)
class _Term:
    name: str
    form: str
    key: str
    source: Source
    entry: ProtectedName | None


class ProtectedNames:
    """Nazwy do sprawdzenia dla książki: lista z konfiguracji i nazwy od modelu."""

    def __init__(self, terms: Sequence[_Term] = ()) -> None:
        self._terms = list(terms)

    @classmethod
    def from_config(cls, config: AppConfig) -> ProtectedNames:
        return cls(
            [
                _Term(entry.name, form, name_key(form), "list", entry)
                for entry in config.protected_names.names
                for form in entry.all_forms
            ]
        )

    def with_terms(self, names: Iterable[str]) -> ProtectedNames:
        """Dokłada nazwy od modelu (całe słowa); te, które lista już zna, pomija."""
        terms = list(self._terms)
        known = {term.key for term in terms}
        for name in names:
            key = name_key(name)
            if key and key not in known and not self.find(name):
                terms.append(_Term(name.strip(), name.strip(), key, "model", None))
                known.add(key)
        return ProtectedNames(terms)

    def without(self, entries: Collection[str]) -> ProtectedNames:
        """Bez nazw wpisów `entries` (np. wyjątku z domeny publicznej w tytułach stron)."""
        return ProtectedNames([t for t in self._terms if t.entry is None or t.name not in entries])

    def find(self, text: str) -> list[Hit]:
        """Chronione nazwy w tekście, każda raz, w kolejności listy."""
        padded = f" {name_key(text)} "
        hits: dict[str, Hit] = {}
        for term in self._terms:
            if term.name not in hits and f" {term.key} " in padded:
                hits[term.name] = Hit(term.name, term.form, term.source, term.entry)
        return list(hits.values())

    def problems(self, fields: Iterable[tuple[str, str]]) -> list[str]:
        """„pole: nazwa” dla każdego pola z chronioną nazwą."""
        return [
            f"{label}: {', '.join(map(str, hits))}"
            for label, text in fields
            if (hits := self.find(text))
        ]


# --- Temat ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class ThemeDecision:
    """Chronione nazwy w temacie książki i czy wolno użyć wyjątku z domeny publicznej."""

    hits: list[Hit]
    allowed: list[ProtectedName]  # wpisy, których wyjątek pasuje do rynku i stylu książki
    reasons: list[str]  # dlaczego wyjątek nie pasuje (po polsku, do konsoli)
    market: str
    style: str

    @property
    def mode(self) -> Literal["generic", "public_domain"] | None:
        if not self.hits:
            return None
        allowed = {entry.name for entry in self.allowed}
        return "public_domain" if all(hit.name in allowed for hit in self.hits) else "generic"

    @property
    def public_domain(self) -> list[ProtectedName]:
        return self.allowed if self.mode == "public_domain" else []

    @property
    def generic_hint(self) -> str:
        """Tematy ogólne z listy dla nazw w temacie, podpowiedź dla modelu."""
        return "; ".join(dict.fromkeys(hit.generic for hit in self.hits if hit.generic))


def theme_decision(theme: str, market: str, style: str, config: AppConfig) -> ThemeDecision:
    hits = ProtectedNames.from_config(config).find(theme)
    allowed: list[ProtectedName] = []
    reasons: list[str] = []
    for hit in hits:
        exception = None if hit.entry is None else hit.entry.public_domain
        if exception is None:
            continue
        if market not in exception.markets:
            reasons.append(
                f"{hit.form}: rynek {market} nie jest dozwolony dla postaci z domeny publicznej "
                f"(dozwolone: {', '.join(exception.markets)}); książka powstanie dla tematu "
                "ogólnego"
            )
        elif style not in exception.styles:
            reasons.append(
                f"{hit.form}: styl {style} nie jest dozwolony dla postaci z domeny publicznej "
                f"(dozwolone: {', '.join(exception.styles)}); książka powstanie dla tematu "
                "ogólnego"
            )
        else:
            assert hit.entry is not None
            allowed.append(hit.entry)
    return ThemeDecision(hits, allowed, reasons, market, style)


def spec_decision(spec: BookSpec, config: AppConfig) -> ThemeDecision:
    return theme_decision(spec.theme, spec.market, spec.style, config)


def make_theme_check(
    decision: ThemeDecision, model_terms: Iterable[str], generic_theme: str
) -> ThemeCheck | None:
    """Wpis `ideas.json` → `theme_check`; None, gdy ani lista, ani model nie znalazły nazwy."""
    terms = [ProtectedTerm(name=hit.name, source="list") for hit in decision.hits]
    names = ProtectedNames(
        [_Term(h.name, h.form, name_key(h.form), "list", h.entry) for h in decision.hits]
    )
    for term in ProtectedNames().with_terms(model_terms)._terms:
        known = {name_key(t.name) for t in terms}
        if term.key not in known and not names.find(term.name):
            terms.append(ProtectedTerm(name=term.name, source="model"))
    if not terms:
        return None
    if decision.mode == "public_domain":
        exception = decision.public_domain[0].public_domain
        assert exception is not None
        return ThemeCheck(
            protected_terms=terms,
            mode="public_domain",
            market=decision.market,
            style=decision.style,
            source=exception.source,
            checked=exception.checked.isoformat(),
        )
    return ThemeCheck(
        protected_terms=terms,
        generic_theme=generic_theme.strip() or decision.generic_hint or None,
        mode="generic",
        market=decision.market,
        style=decision.style,
    )


# --- Teksty książki --------------------------------------------------------------------------


@dataclass(frozen=True)
class BookNames:
    """Nazwy do kontroli tekstów jednej książki. `titles` to nazwy dla tytułów stron: bez
    wpisów z wyjątkiem z domeny publicznej, które ta książka może nazywać."""

    names: ProtectedNames
    titles: ProtectedNames

    def idea_problems(self, idea: PageIdea) -> list[str]:
        return self.titles.problems([("title", idea.title)]) + self.names.problems(
            [("scene", idea.scene), *(("elements", e) for e in idea.elements)]
        )


def book_names(
    config: AppConfig, spec: BookSpec, theme_check: ThemeCheck | None = None
) -> BookNames:
    names = ProtectedNames.from_config(config)
    if theme_check is not None:
        names = names.with_terms(term.name for term in theme_check.protected_terms)
    allowed = [entry.name for entry in spec_decision(spec, config).public_domain]
    return BookNames(names, names.without(allowed) if allowed else names)


def metadata_fields(book: BookMetadata, anchors: Sequence[str] = ()) -> list[tuple[str, str]]:
    """Pola metadanych i motywy tematu, w których nie może być chronionej nazwy."""
    fields = [
        ("title", book.title),
        ("subtitle", book.subtitle),
        ("description", book.description),
        ("headline", book.headline or ""),
        ("about", book.about or ""),
        ("closing", book.closing or ""),
    ]
    fields += [(f"benefits[{i}]", text) for i, text in enumerate(book.benefits)]
    fields += [(f"keywords[{i}]", text) for i, text in enumerate(book.keywords)]
    fields += [(f"theme_anchors[{i}]", text) for i, text in enumerate(anchors)]
    return fields


def ideas_problems(names: BookNames, ideas: BookIdeas, ids: Collection[str]) -> list[str]:
    """Chronione nazwy w metadanych i w pomysłach `ids` z `ideas.json` (np. po ręcznej
    edycji), w formie `ideas.json: idea_07: scene: Grinch`."""
    problems = [
        f"book.{p}" for p in names.names.problems(metadata_fields(ideas.book, ideas.theme_anchors))
    ]
    problems += [
        f"{idea.id}: {p}"
        for idea in ideas.pages
        if idea.id in ids
        for p in names.idea_problems(idea)
    ]
    return problems


# --- Prompt modelu tekstowego ----------------------------------------------------------------

GENERIC_RULE = """
Protected names: the theme names {names}, which belong to a trademark or a copyrighted work. \
Use them only as inspiration for a generic theme ({generic}): keep only the general category \
(kind of toy, animal, holiday, mood, type of play) and plan the whole book, its metadata and \
every scene from the generic theme. Never write these names, and never show anything that \
points to the original work or product: its characters, their looks, outfits or marks, logos, \
plot, quotes or places. The theme rule applies to the generic theme.
"""

PUBLIC_DOMAIN_RULE = """
Public domain: the theme names {names}, which is in the public domain for this book. You may \
build the book around the original book's world and characters, drawn as in that original \
book. Their names may appear only in page titles, never in the book title, subtitle, \
description, keywords, `scene` or `elements`: there describe each character by its look \
instead:
{looks}
Never use anything from later film or cartoon versions.
"""


def protected_prompt(spec: BookSpec, config: AppConfig) -> str:
    """Reguła tematu z chronioną nazwą dla modelu tekstowego (część `profile_prompt()`).
    Bez nazw w temacie pusta, więc prompty innych książek się nie zmieniają."""
    decision = spec_decision(spec, config)
    if decision.mode is None:
        return ""
    names = ", ".join(dict.fromkeys(hit.form for hit in decision.hits))
    if decision.mode == "generic":
        return GENERIC_RULE.format(names=names, generic=decision.generic_hint)
    looks = "\n".join(
        f"- {name}: {look}"
        for entry in decision.public_domain
        if entry.public_domain is not None
        for name, look in entry.public_domain.look.items()
    )
    return PUBLIC_DOMAIN_RULE.format(names=names, looks=looks or "- (none listed)")


def avoid_traits(spec: BookSpec, config: AppConfig) -> list[str]:
    """Cechy wersji chronionej dla QA (`protected_character`), tylko w trybie wyjątku. Do
    promptu obrazu nie trafiają, bo nazwana cecha przyciąga model."""
    return [
        trait
        for entry in spec_decision(spec, config).public_domain
        if entry.public_domain is not None
        for trait in entry.public_domain.avoid
    ]
