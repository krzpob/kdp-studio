"""Wyjątki aplikacji (D11): jedyny sposób, w jaki usługa zgłasza, że nie wykonała zadania.

CLI zamienia je na kody wyjścia z §9.3 (`cli.EXIT_CODES`), a UI pokazuje słowami.
"""

from __future__ import annotations

from collections.abc import Sequence


class AppError(Exception):
    """Wspólna podstawa; `errors` to komunikaty dla użytkownika, po jednym na problem."""

    def __init__(self, errors: Sequence[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = list(errors)


class DataError(AppError):
    """Złe dane: żądanie, konfiguracja, pliki książki albo krok zrobiony za wcześnie."""


class BookBusyError(AppError):
    """Na katalogu książki pracuje inne uruchomienie (`BookLock`, FR-17)."""


class BudgetExceededError(AppError):
    """Koszt książki sięgnął limitu (FR-10)."""


class ProviderFailedError(AppError):
    """Błąd krytyczny dostawcy po ponowieniach."""
