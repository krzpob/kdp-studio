"""Interfejs sterownika scenariuszy (NFR-14): zamiary użytkownika, bez szczegółów interfejsu.

Kroki znają tylko ten plik. Sterownik (dziś CLI i usługi, od #100 także Selenium) tłumaczy
zamiar na polecenia, wywołania usług albo kliknięcia. Jeden scenariusz to jedna książka.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

from kdp_studio.cli import ExitCode
from kdp_studio.pipeline.manifest import BookStatus, PageStatus


@dataclass(frozen=True)
class Result:
    """Wynik akcji: kod z §9.3 (UI pokazuje go słowami) i komunikaty dla użytkownika."""

    code: ExitCode
    output: str


@dataclass(frozen=True)
class PageState:
    status: PageStatus
    raw: str | None  # skrót surowej grafiki z dysku
    final: str | None  # skrót gotowej strony z dysku
    prompt: str  # opis, z którego powstaje grafika


@dataclass(frozen=True)
class BookState:
    status: BookStatus
    error: str | None
    cost_usd: float
    pages: dict[int, PageState]
    interior_pages: int | None  # strony w zapisanym interior.pdf; None: nie ma pliku
    saved_min_price: Decimal | None  # cena minimalna z manifestu, którą pokazuje lista książek
    description: str | None = None  # description.html; None: nie ma pliku
    cover_front: str | None = None  # strona na przodzie okładki; None: okładki nie ma
    cover_thumb_px: int | None = None  # szerokość cover/thumb.png (#135); None: nie ma pliku
    cover_phrase: str | None = None  # wyróżniona fraza tytułu na okładce (#159)
    aplus_headline: str | None = None  # nagłówek modułu z okładkami w manifeście (FR-24)
    aplus_layout: str | None = None  # układ A+ w manifeście
    aplus_modules: tuple[str, ...] = ()  # moduły A+ z grafikami
    published_asin: str | None = None  # ASIN z wpisu publikacji (FR-28); None: bez wpisu
    keywords: tuple[str, ...] = ()  # słowa kluczowe z ideas.json
    title: str | None = None  # tytuł z ideas.json


@dataclass(frozen=True)
class Plan:
    """Plan kroku przed płatnym przebiegiem (#90): co zrobi i szacowany koszt."""

    pages: list[int]  # strony, które krok wygeneruje
    cost_usd: float  # bez ponowień
    unit_cost_usd: float  # szacowany koszt jednej grafiki
    limit_usd: float  # limit kosztu książki, który obowiązuje krok


@dataclass(frozen=True)
class IdeasPlan:
    """Plan wymiany pomysłów (`ideas --redo`) przed płatnym przebiegiem."""

    pages: list[int]  # strony, których pomysły plan wymienia
    call_kinds: set[str]  # rodzaje wywołań, np. „wywołania modelu tekstowego”
    cost_usd: float  # bez ponowień


# Scena, którą fałszywy model tekstu wymyśla przy wymianie pomysłu.
NEW_IDEA_SCENE = "A dinosaur flies a red kite over the green hills"


@dataclass(frozen=True)
class Price:
    printing_cost: Decimal
    min_price: Decimal
    currency: str


class Driver(Protocol):
    def new_book(
        self, theme: str, pages: int, *, max_cost: str | None = None, strict: bool = False
    ) -> Result:
        """Cała książka od tematu: pomysły, grafiki, strony wstępne i wnętrze."""
        ...

    def new_book_from_scenes(self, theme: str, scenes: list[str]) -> Result:
        """Cała książka z własnych scen, po jednej na stronę."""
        ...

    def new_book_with_character(self, theme: str, pages: int, name: str, look: str) -> Result:
        """Cała książka z bohaterem, którego model wstawia do scen po imieniu."""
        ...

    def redo_pages(self, pages: list[int]) -> Result:
        """Nowe grafiki wybranych stron, reszta bez zmian."""
        ...

    def plan_redo_pages(self, pages: list[int]) -> Plan:
        """Plan i szacowany koszt nowych grafik wybranych stron, bez wywołań API."""
        ...

    def redo_ideas(self, pages: list[int]) -> Result:
        """Nowe pomysły od modelu w miejsce pomysłów wybranych stron (`NEW_IDEA_SCENE`)."""
        ...

    def plan_redo_ideas(self, pages: list[int]) -> IdeasPlan:
        """Plan i szacowany koszt wymiany pomysłów wybranych stron, bez wywołań API."""
        ...

    def change_limit(self, limit: str) -> Result:
        """Nowy limit kosztu książki dla następnych kroków (#128)."""
        ...

    def rename_book(self, title: str) -> Result:
        """Nowy tytuł książki w jej metadanych, bez wywołań API."""
        ...

    def finish_book(self) -> Result:
        """Gotowe strony i wnętrze z obecnych grafik, bez wywołań API."""
        ...

    def make_cover(self, front_page: int, *, force: bool = False) -> Result:
        """Okładka bez koloru (bez modeli) z wybraną stroną na przodzie; `force`: także
        opublikowanej książki (FR-28)."""
        ...

    def mark_published(self, asin: str) -> Result:
        """Książka opublikowana w KDP z tym ASIN-em, bez wywołań API (FR-28)."""
        ...

    def market_copy(self, market: str) -> Result:
        """Kopia książki na inny rynek (FR-29): jedno wywołanie modelu tekstu."""
        ...

    def copy_state(self) -> BookState | None:
        """Stan kopii na inny rynek; None, gdy kopia nie powstała."""
        ...

    def new_keywords(self) -> Result:
        """Nowe słowa kluczowe od modelu tekstu; tytuł i podtytuł zostają."""
        ...

    def make_aplus(self, layout: str | None = None) -> Result:
        """A+ Content z obecnych stron i okładki; teksty pisze model, chyba że są poprawione.
        `layout` wybiera układ. Bez kontroli grafik z modelu."""
        ...

    def edit_aplus_headline(self, headline: str) -> Result:
        """Nowy nagłówek modułu z okładkami w tekstach A+, bez wywołań API."""
        ...

    def add_reserve_ideas(self, count: int) -> None:
        """Więcej pomysłów w zapasie książki, dopisanych ręcznie do ideas.json (FR-17)."""
        ...

    def add_pages(self, count: int) -> Result:
        """Nowe strony na końcu książki, bez grafik (FR-32); pomysły od modelu tylko, gdy
        zapas nie wystarcza."""
        ...

    def continue_book(self) -> Result:
        """Kolejne kroki książki (grafiki, składanie) do gotowej, jak kreator UI."""
        ...

    def book_price(self, market: str) -> Price:
        """Koszt druku i cena minimalna książki na rynku."""
        ...

    def forget_price(self) -> None:
        """Książka jak sprzed zapisywania ceny: bez ceny w manifeście."""
        ...

    def book_state(self) -> BookState | None:
        """Stan książki; None, gdy książka nie powstała."""
        ...

    def api_calls(self) -> int:
        """Liczba wywołań fałszywych dostawców od początku scenariusza."""
        ...
