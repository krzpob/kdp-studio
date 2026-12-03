"""Modele danych pipeline'u (spec §8.2)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

PAGES_MIN = 1
PAGES_MAX = 200
MAX_CHARACTERS = 3  # FR-27: wygląd każdego bohatera wydłuża każdy prompt obrazu

NonEmptyStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Character(BaseModel):
    """Bohater książki (FR-27)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Wygląd trafia do każdego promptu obrazu, po angielsku. Imię i charakter nigdy: model
    # obrazu mógłby napisać imię, więc dostaje je tylko model tekstowy.
    look: NonEmptyStr
    name: NonEmptyStr | None = None
    personality: NonEmptyStr | None = None

    @field_validator("*", mode="before")
    @classmethod
    def _one_line(cls, value: object) -> object:
        return " ".join(value.split()) if isinstance(value, str) else value


class UserScene(BaseModel):
    """Scena napisana przez użytkownika (FR-26), w dowolnym języku."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: NonEmptyStr
    scene: NonEmptyStr
    elements: list[NonEmptyStr] = Field(default_factory=list)
    characters: list[NonEmptyStr] = Field(default_factory=list)  # FR-27: bohaterowie w scenie


class BookSpec(BaseModel):
    """Zwalidowane parametry wejściowe książki (FR-01, FR-02).

    Pola `age`, `style` i `format` to klucze profili; ich istnienie sprawdza
    `kdp_studio.validation.validate_book_spec`, bo wymaga to wczytanej konfiguracji.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    theme: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    age: str
    style: str
    format: str
    pages: Annotated[int, Field(ge=PAGES_MIN, le=PAGES_MAX)]
    front_matter_pages: Annotated[int, Field(ge=0)]
    market: str = "US"  # FR-19, klucz z markets.yaml; stara książka bez rynku to US
    single_sided: bool = True  # FR-22, D8: grafika na prawej stronie, pusty tył
    # FR-26: własne sceny, po jednej na stronę; puste: sceny wymyśla model.
    scenes: tuple[UserScene, ...] = ()
    characters: tuple[Character, ...] = ()  # FR-27
    # FR-21: `no logos, no brand marks` w stałych ograniczeniach promptu. Książki sprzed FR-21
    # (manifest bez tego pola) zostają przy starych promptach, żeby `images` nie generowało
    # od nowa wszystkich gotowych stron przez zmieniony hash promptu.
    logo_constraints: bool = True

    @property
    def pages_in_book(self) -> int:
        return pages_in_book(self.pages, self.front_matter_pages, self.single_sided)


KDP_MAX_KEYWORDS = 7


KeywordRole = Literal["audience", "occasion", "theme"]


class KeywordPlan(BaseModel):
    """Rola słowa kluczowego (FR-03): kto szuka, przy jakiej okazji albo jakiego motywu.

    Słowo tematu (`theme`) podaje motywy po angielsku tak, jak w scenach stron, żeby kod
    sprawdził, że książka naprawdę je pokazuje (`ideas.keyword_support()`); „cute animals”
    to np. `["puppy", "kitten"]`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    phrase: NonEmptyStr
    role: KeywordRole
    motifs: list[NonEmptyStr] = Field(default_factory=list)


class BookMetadata(BaseModel):
    """Metadane pod listing KDP (FR-03)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: NonEmptyStr
    subtitle: Annotated[str, StringConstraints(strip_whitespace=True)]
    # Zwykły tekst: hasło i akapit opisu bez znaczników (np. do tylnej okładki, FR-15).
    description: NonEmptyStr
    keywords: Annotated[list[NonEmptyStr], Field(max_length=KDP_MAX_KEYWORDS)]
    # Części opisu KDP od modelu (FR-03): fragmenty HTML tylko z <b>, <i>, <u>. Opis składa z nich
    # program (pipeline/listing.py). Brak w plikach sprzed zmiany: opis bierze wtedy `description`.
    headline: str | None = None
    about: str | None = None
    benefits: list[NonEmptyStr] = Field(default_factory=list)
    closing: str | None = None
    # Role słów kluczowych od modelu (od 02.12.2026); w starszych plikach pusta. Słowo, którego
    # nie ma już w `keywords` (np. poprawione ręcznie), program pomija.
    keyword_plan: list[KeywordPlan] = Field(default_factory=list)


class PageIdea(BaseModel):
    """Pomysł na jedną stronę kolorowanki (FR-03)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: Annotated[str, Field(pattern=r"^idea_\d{2,}$")]
    title: NonEmptyStr
    scene: NonEmptyStr  # po angielsku, gotowe do promptu obrazu
    elements: list[NonEmptyStr]
    # Cechy sceny do kontroli różnorodności (FR-03b), po angielsku, małymi literami.
    # None w plikach sprzed FR-03b i po ręcznej edycji bez cech: pomiar je pomija.
    subject: str | None = None  # rodzaj głównej postaci, np. "kitten"; "none" dla wzorów
    characters: Annotated[int, Field(ge=0)] | None = None  # liczba postaci w scenie
    action: str | None = None  # główna czynność, czasownik w formie podstawowej
    setting: str | None = None  # miejsce akcji, np. "living room"
    # FR-27: bohaterowie książki widoczni w scenie (`characters.cast_ids()`); None: nie podano.
    cast: list[NonEmptyStr] | None = None
    # FR-26: `user` to scena użytkownika (tylko przetłumaczona), `model` to scena wymyślona.
    source: Literal["user", "model"] = "model"


class RejectedIdea(BaseModel):
    """Pomysł odrzucony przez weryfikację (FR-03a)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    scene: str
    reason: str


class RevisedIdea(BaseModel):
    """Pomysł poprawiony przez weryfikację; `id` wskazuje go w `pages`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    original_title: str
    original_scene: str
    reason: str


class FlaggedIdea(BaseModel):
    """Uwaga weryfikacji do sceny użytkownika (FR-26); sama scena zostaje bez zmian."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    reason: str


class IdeaReview(BaseModel):
    """Ślad weryfikacji pomysłów zapisany w `ideas.json` (FR-03a)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    rejected: list[RejectedIdea] = []
    revised: list[RevisedIdea] = []
    flagged: list[FlaggedIdea] = []  # FR-26: uwagi do scen użytkownika
    added: int = 0  # pomysły dogenerowane w miejsce odrzuconych
    rounds: int = 1


class DiversityReport(BaseModel):
    """Rozkład cech stron książki (FR-03b), zapisany w `ideas.json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    pages: int  # liczba stron, na których liczono rozkład (bez zapasu)
    characters: dict[str, int] = {}  # liczba postaci → liczba stron
    actions: dict[str, int] = {}  # najczęstsze wartości, malejąco
    settings: dict[str, int] = {}
    elements: dict[str, int] = {}
    cast: dict[str, int] = {}  # FR-27: bohater → liczba stron, także 0
    issues: list[str] = []  # problemy, które zostały po wyrównaniu (po polsku)
    moved_from_reserve: int = 0  # pomysły zamienione z zapasem
    revised: int = 0  # pomysły poprawione przez LLM dla różnorodności


class ProtectedTerm(BaseModel):
    """Chroniona nazwa w temacie (FR-21): z listy `protected_names.yaml` albo od modelu."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: NonEmptyStr
    source: Literal["list", "model"]


class ThemeCheck(BaseModel):
    """Sprawdzenie tematu (FR-21), zapisane w `ideas.json`, gdy temat zawierał chronioną nazwę.

    `generic`: książka powstała dla tematu ogólnego. `public_domain`: wyjątek z listy dla
    rynku i stylu książki; wtedy `source` i `checked` pochodzą z wpisu."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    protected_terms: list[ProtectedTerm] = []
    generic_theme: str | None = None
    mode: Literal["generic", "public_domain"] = "generic"
    market: str | None = None
    style: str | None = None
    source: str | None = None
    checked: str | None = None

    @property
    def names(self) -> list[str]:
        return [term.name for term in self.protected_terms]


class KeywordHistory(BaseModel):
    """Słowa kluczowe zastąpione przez `kdp-studio keywords` (FR-03), od najstarszych."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    keywords: list[str]
    keyword_plan: list[KeywordPlan] = Field(default_factory=list)
    replaced_at: str


class BookIdeas(BaseModel):
    """Zawartość `ideas.json`: pierwsze `pages` pomysłów to strony, reszta to zapas."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    book: BookMetadata
    pages: list[PageIdea]
    review: IdeaReview | None = None  # None: weryfikacja wyłączona
    # FR-03b: miejsca, przedmioty i czynności, których wymaga sam temat (np. "kitchen" dla
    # „Kotki w kuchni”); nie podlegają limitom różnorodności.
    theme_anchors: list[str] = []
    diversity: DiversityReport | None = None  # FR-03b
    theme_check: ThemeCheck | None = None  # FR-21; None: temat bez chronionej nazwy

    keyword_history: list[KeywordHistory] = []  # `kdp-studio keywords`


class PagePrompt(BaseModel):
    """Gotowy prompt obrazu dla jednego pomysłu (FR-04)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    idea_id: Annotated[str, Field(pattern=r"^idea_\d{2,}$")]
    prompt: NonEmptyStr


class BookPrompts(BaseModel):
    """Zawartość `prompts.json`: wspólny blok stylu i prompt każdego pomysłu."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    style_block: NonEmptyStr
    pages: list[PagePrompt]


def pages_per_image(single_sided: bool) -> int:
    """Strony fizyczne na jedną grafikę: z pustym tyłem (druk jednostronny, D8) albo bez."""
    return 2 if single_sided else 1


def pages_in_book(pages: int, front_matter_pages: int, single_sided: bool = True) -> int:
    """Strony fizyczne książki (FR-02, FR-22): strony wstępne + grafiki, przy druku
    jednostronnym każda z pustym tyłem, zaokrąglone w górę do parzystej (KDP i tak zaokrągla,
    a liczba stron wyznacza grzbiet okładki)."""
    total = front_matter_pages + pages * pages_per_image(single_sided)
    return total + total % 2
