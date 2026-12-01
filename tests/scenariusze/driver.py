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

    def finish_book(self) -> Result:
        """Gotowe strony i wnętrze z obecnych grafik, bez wywołań API."""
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
