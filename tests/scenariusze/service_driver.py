"""Sterownik usług (NFR-14, D11): woła `services/` bezpośrednio, bez CLI i bez konsoli.

Akcje, które nie mają jeszcze usługi (nowa książka), dziedziczy ze sterownika CLI. Nowa
usługa to kolejna metoda nadpisana tutaj.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

from kdp_studio import cli
from kdp_studio.cli import EXIT_CODES, ExitCode
from kdp_studio.config import load_config
from kdp_studio.pipeline.pdf import read_bilevel_pages
from kdp_studio.services.errors import AppError
from kdp_studio.services.finalize import FinalizeRequest, finalize_book
from kdp_studio.services.images import ImagesRequest, images_book, images_plan
from kdp_studio.services.price import PriceRequest, price_book
from kdp_studio.services.state import book_state
from tests.scenariusze.cli_driver import CliDriver, file_sha256
from tests.scenariusze.driver import BookState, PageState, Plan, Price, Result


@dataclass
class RecordedProgress:
    """Port `Progress`, który tylko zapamiętuje, co dostał."""

    steps: list[str] = field(default_factory=list)
    infos: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    tracked: list[tuple[str, int, int]] = field(default_factory=list)  # nazwa, całość, zrobione

    def step_started(self, step: str) -> None:
        self.steps.append(f"start {step}")

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        self.steps.append(f"koniec {step}")

    @contextmanager
    def track(self, label: str, total: int) -> Iterator[Callable[[], None]]:
        done = 0

        def advance() -> None:
            nonlocal done
            done += 1

        yield advance
        self.tracked.append((label, total, done))

    def info(self, message: str) -> None:
        self.infos.append(message)

    def warning(self, message: str) -> None:
        self.warnings.append(message)


class ServiceDriver(CliDriver):
    def redo_pages(self, pages: list[int]) -> Result:
        progress = RecordedProgress()
        request = ImagesRequest(book=self._book_dir(), redo=[str(page) for page in pages])
        try:
            # Dostawców podmienia w module `cli` fixture scenariuszy, jak w testach CLI.
            result = images_book(load_config(), request, progress, cli._factory())
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        code = ExitCode.OK if result.complete else ExitCode.PARTIAL
        return Result(code, "\n".join(progress.infos + progress.warnings))

    def plan_redo_pages(self, pages: list[int]) -> Plan:
        request = ImagesRequest(book=self._book_dir(), redo=[str(page) for page in pages])
        plan = images_plan(load_config(), request)
        units = {call.unit_cost_usd for item in plan.items for call in item.calls}
        if len(units) != 1:
            raise RuntimeError(f"plan bez jednej ceny grafiki: {units}")
        return Plan(
            pages=[int(item.name.removeprefix("page_")) for item in plan.items],
            cost_usd=plan.cost_usd,
            unit_cost_usd=units.pop(),
        )

    def finish_book(self) -> Result:
        progress = RecordedProgress()
        try:
            result = finalize_book(load_config(), FinalizeRequest(book=self._book_dir()), progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        code = ExitCode.OK if result.complete else ExitCode.PARTIAL
        return Result(code, "\n".join(progress.infos + progress.warnings))

    def book_price(self, market: str) -> Price:
        request = PriceRequest(book=self._book_dir(), markets=[market])
        quote = price_book(load_config(), request, RecordedProgress()).markets[0].quote
        return Price(quote.cost_display, quote.min_price, quote.currency)

    def book_state(self) -> BookState | None:
        book = self._find_book()
        if book is None:
            return None
        state = book_state(book)
        pricing = state.manifest.pricing
        return BookState(
            status=state.manifest.status,
            error=state.manifest.error,
            cost_usd=state.manifest.cost_usd,
            pages={
                page.info.page: PageState(
                    status=page.info.status,
                    raw=None if page.raw is None else file_sha256(page.raw),
                    final=None if page.final is None else file_sha256(page.final),
                    prompt=page.info.prompt,
                )
                for page in state.pages
            },
            interior_pages=(
                None
                if state.interior is None
                else len(read_bilevel_pages(state.interior.read_bytes()))
            ),
            saved_min_price=None if pricing is None else pricing.min_price,
        )
