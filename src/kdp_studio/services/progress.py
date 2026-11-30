"""Port `Progress` (D11): co usługa mówi w trakcie pracy, niezależnie od interfejsu.

CLI wypisuje to na konsolę, a UI pokaże w przeglądarce. Adapter tylko pokazuje: zdarzenia do
`kdp-studio.log` (NFR-09) zapisują funkcje z tego modułu, więc log nie zależy od adaptera.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Protocol

from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.cost import CostTracker

_log = logging.getLogger(__name__)


class Progress(Protocol):
    def step_started(self, step: str) -> None:
        """Początek kroku książki, np. `finalize`."""
        ...

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        """Krok się udał; `cost_usd` to koszt kroku albo None, gdy krok nie woła API.
        Nieudany krok kończy się wyjątkiem, bez tego zdarzenia."""
        ...

    def track(self, label: str, total: int) -> AbstractContextManager[Callable[[], None]]:
        """Praca z `total` części; zwraca funkcję, którą usługa woła po każdej części."""
        ...

    def info(self, message: str) -> None: ...

    def warning(self, message: str) -> None: ...


def warn(progress: Progress, lines: Sequence[str]) -> None:
    """Ostrzeżenia dla użytkownika i do logu książki."""
    for line in lines:
        progress.warning(line)
        log_event(_log, logging.WARNING, "warning", message=line)


@contextmanager
def run_step(
    progress: Progress, timer: StepTimer, step: str, costs: CostTracker | None = None
) -> Iterator[None]:
    """Krok z pomiarem czasu i kosztu: zdarzenia step_start i step_end w logu oraz w porcie."""
    spent = 0.0 if costs is None else costs.spent
    progress.step_started(step)
    with timer.step(step, _log):
        yield
    cost = None if costs is None else costs.spent - spent
    progress.step_finished(step, timer.steps[-1][1], cost)
