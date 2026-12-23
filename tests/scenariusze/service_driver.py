"""Sterownik usług (NFR-14, D11): woła `services/` bezpośrednio, bez CLI i bez konsoli.

Akcje, które nie mają jeszcze usługi (książka z własnych scen albo z bohaterem), dziedziczy
ze sterownika CLI. Nowa usługa to kolejna metoda nadpisana tutaj.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from kdp_studio import cli
from kdp_studio.book_input import BookInput, CoverInput
from kdp_studio.cli import EXIT_CODES, ExitCode
from kdp_studio.config import AppConfig, load_config
from kdp_studio.pipeline.listing import DESCRIPTION_FILE
from kdp_studio.pipeline.pdf import read_bilevel_pages
from kdp_studio.pipeline.plan import CALL_LABELS
from kdp_studio.services.aplus import (
    AplusRequest,
    SaveAplusTextsRequest,
    aplus_book,
    read_aplus_texts,
    save_aplus_texts,
)
from kdp_studio.services.common import open_book
from kdp_studio.services.cover import CoverRequest, cover_book
from kdp_studio.services.errors import AppError
from kdp_studio.services.finalize import FinalizeRequest, finalize_book
from kdp_studio.services.front_matter import FrontMatterRequest, front_matter_book
from kdp_studio.services.ideas import (
    RedoIdeasRequest,
    SaveIdeasRequest,
    redo_ideas,
    redo_ideas_plan,
    save_ideas,
)
from kdp_studio.services.images import ImagesRequest, images_book, images_plan
from kdp_studio.services.market_copy import MarketCopyRequest, market_copy
from kdp_studio.services.new_book import NewBookRequest, new_book
from kdp_studio.services.pages import AddPagesRequest, add_pages
from kdp_studio.services.price import PriceRequest, price_book
from kdp_studio.services.providers import ProviderFactory, set_book_limit
from kdp_studio.services.published import PublishedRequest, mark_published
from kdp_studio.services.state import WizardKey, book_state, current_step, wizard_steps
from tests.scenariusze.cli_driver import (
    MORE_IDEAS,
    CliDriver,
    aplus_headline,
    aplus_modules,
    cover_thumb_px,
    file_sha256,
    new_ideas_response,
    text_of,
)
from tests.scenariusze.driver import BookState, IdeasPlan, PageState, Plan, Price, Result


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


Service = Callable[[AppConfig, Path, RecordedProgress, ProviderFactory], Any]


# Kroki kreatora (FR-25, UI-6) po pomysłach: te same usługi, które uruchamia UI, jak kreator
# bez limitu kosztu w zapytaniu: każda bierze limit książki z manifestu (#128).
WIZARD: dict[WizardKey, Service] = {
    "images": lambda c, b, p, f: images_book(c, ImagesRequest(book=b), p, f),
    "front-matter": lambda c, b, p, f: front_matter_book(c, FrontMatterRequest(book=b), p, f),
    "finalize": lambda c, b, p, f: finalize_book(c, FinalizeRequest(book=b), p),
    "cover": lambda c, b, p, f: cover_book(c, CoverRequest(book=b), p, f),
}


def _wizard(
    config: AppConfig, book: Path, progress: RecordedProgress, factory: ProviderFactory
) -> ExitCode:
    """Kroki kreatora od bieżącego do gotowej książki (FR-25, UI-6)."""
    done: set[WizardKey] = set()
    while True:
        manifest = open_book(book).manifest
        step = current_step(wizard_steps(manifest, config.settings.interior.pdf))
        if step is None:
            return ExitCode.OK
        if step.key in done:  # krok skończył się, ale książka nadal na niego czeka
            return ExitCode.PARTIAL
        done.add(step.key)
        if not WIZARD[step.key](config, book, progress, factory).complete:
            return ExitCode.PARTIAL


class ServiceDriver(CliDriver):
    def new_book(
        self, theme: str, pages: int, *, max_cost: str | None = None, strict: bool = False
    ) -> Result:
        """Jak kreator UI: pomysły, potem kolejne kroki z `wizard_steps()` do gotowej książki."""
        values = BookInput(
            theme=theme,
            pages=pages,
            age="przedszkole",
            style="kawaii",
            strict=strict or None,
        )
        if max_cost is not None:  # jak pole limitu w formularzu: cała książka
            values = values.model_copy(update={"max_cost": float(max_cost)})
        config = load_config()
        progress = RecordedProgress()
        factory = cli._factory()

        def result(code: ExitCode, *lines: str) -> Result:
            return Result(code, "\n".join([*lines, *progress.infos, *progress.warnings]))

        try:
            book = new_book(config, NewBookRequest(values=values), progress, factory).book
            return result(_wizard(config, book, progress, factory))
        except AppError as e:
            return result(EXIT_CODES[type(e)], *e.errors)

    def add_pages(self, count: int) -> Result:
        self._fakes.answer("_LLMMoreIdeas", MORE_IDEAS)
        request = AddPagesRequest(book=self._book_dir(), add=count)
        return self._call(lambda c, p: add_pages(c, request, p, cli._factory()))

    def continue_book(self) -> Result:
        """Jak „Dalej” w kreatorze UI: kroki z `wizard_steps()` do gotowej książki."""
        config = load_config()
        progress = RecordedProgress()
        try:
            code = _wizard(config, self._book_dir(), progress, cli._factory())
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        return Result(code, "\n".join(progress.infos + progress.warnings))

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
            limit_usd=plan.limit_usd,
        )

    def redo_ideas(self, pages: list[int]) -> Result:
        ids = self._idea_ids(pages)
        self._fakes.answer("_LLMMoreIdeas", new_ideas_response(len(ids)))
        progress = RecordedProgress()
        request = RedoIdeasRequest(book=self._book_dir(), ids=ids)
        try:
            redo_ideas(load_config(), request, progress, cli._factory())
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        return Result(ExitCode.OK, "\n".join(progress.infos + progress.warnings))

    def plan_redo_ideas(self, pages: list[int]) -> IdeasPlan:
        request = RedoIdeasRequest(book=self._book_dir(), ids=self._idea_ids(pages))
        plan = redo_ideas_plan(load_config(), request)
        return IdeasPlan(
            pages=self._pages_of([i for item in plan.items for i in item.name.split(", ")]),
            call_kinds={CALL_LABELS[c.kind] for item in plan.items for c in item.calls},
            cost_usd=plan.cost_usd,
        )

    def change_limit(self, limit: str) -> Result:
        """Jak pole „Limit kosztu” w UI."""
        progress = RecordedProgress()
        try:
            set_book_limit(load_config(), self._book_dir(), float(limit), progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        return Result(ExitCode.OK, "\n".join(progress.infos))

    def rename_book(self, title: str) -> Result:
        book = self._book_dir()
        state = book_state(book)
        if state.ideas is None:
            raise RuntimeError(f"książka bez pomysłów: {state.ideas_errors}")
        data = state.ideas.model_dump(mode="json")
        data["book"]["title"] = title
        progress = RecordedProgress()
        request = SaveIdeasRequest(book=book, ideas=data, expected_sha256=state.ideas_sha256)
        try:
            save_ideas(load_config(), request, progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        return Result(ExitCode.OK, "\n".join(progress.infos + progress.warnings))

    def finish_book(self) -> Result:
        progress = RecordedProgress()
        try:
            result = finalize_book(load_config(), FinalizeRequest(book=self._book_dir()), progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        code = ExitCode.OK if result.complete else ExitCode.PARTIAL
        return Result(code, "\n".join(progress.infos + progress.warnings))

    def make_cover(self, front_page: int, *, force: bool = False) -> Result:
        cover = CoverInput(page=front_page, color=False, select_pages=False)
        request = CoverRequest(book=self._book_dir(), values=BookInput(cover=cover), force=force)
        return self._call(lambda c, p: cover_book(c, request, p, cli._factory()))

    def mark_published(self, asin: str) -> Result:
        progress = RecordedProgress()
        request = PublishedRequest(book=self._book_dir(), asin=asin)
        try:
            mark_published(load_config(), request, progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        return Result(ExitCode.OK, "\n".join(progress.infos + progress.warnings))

    def make_aplus(self, layout: str | None = None) -> Result:
        self._answer_aplus()
        section = {"qa": False} if layout is None else {"qa": False, "layout": layout}
        request = AplusRequest(
            book=self._book_dir(), values=BookInput.model_validate({"aplus": section})
        )
        return self._call(lambda c, p: aplus_book(c, request, p, cli._factory()))

    def edit_aplus_headline(self, headline: str) -> Result:
        book = self._book_dir()
        texts = read_aplus_texts(book, open_book(book).manifest)
        if texts.copy is None:
            raise RuntimeError(f"książka bez tekstów A+: {texts.errors}")
        data = texts.copy.model_dump(mode="json")
        data["header_fan"]["headline"] = headline
        request = SaveAplusTextsRequest(book=book, texts=data, expected_sha256=texts.sha256)
        return self._call(lambda c, p: save_aplus_texts(c, request, p))

    def _call(self, service: Callable[[AppConfig, RecordedProgress], Any]) -> Result:
        """Usługa z wynikiem `complete`; wyjątek aplikacji to kod z §9.3."""
        progress = RecordedProgress()
        try:
            result = service(load_config(), progress)
        except AppError as e:
            return Result(EXIT_CODES[type(e)], "\n".join(e.errors))
        code = ExitCode.OK if result.complete else ExitCode.PARTIAL
        return Result(code, "\n".join(progress.infos + progress.warnings))

    def book_price(self, market: str) -> Price:
        request = PriceRequest(book=self._book_dir(), markets=[market])
        quote = price_book(load_config(), request, RecordedProgress()).markets[0].quote
        return Price(quote.cost_display, quote.min_price, quote.currency)

    def market_copy(self, market: str) -> Result:
        request = MarketCopyRequest(book=self._book_dir(), market=market)
        return self._call(lambda c, p: market_copy(c, request, p, cli._factory()))

    def _state_of(self, book: Path) -> BookState:
        state = book_state(book)
        pricing, published = state.manifest.pricing, state.manifest.published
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
            description=text_of(book / DESCRIPTION_FILE),
            cover_front=None if state.manifest.cover is None else state.manifest.cover.front_page,
            cover_thumb_px=cover_thumb_px(book, state.manifest),
            cover_phrase=(
                None
                if state.manifest.cover is None or state.manifest.cover.title_layout is None
                else state.manifest.cover.title_layout.phrase
            ),
            aplus_headline=aplus_headline(state.manifest),
            aplus_layout=None if state.manifest.aplus is None else state.manifest.aplus.layout,
            aplus_modules=aplus_modules(state.manifest),
            published_asin=None if published is None else published.asin,
            keywords=() if state.ideas is None else tuple(state.ideas.book.keywords),
            title=None if state.ideas is None else state.ideas.book.title,
        )
