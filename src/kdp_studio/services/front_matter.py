"""Usługa stron wstępnych z modelem obrazu (FR-14, FR-23, FR-25 UI-6).

`front_matter_book()` to `kdp-studio front-matter`: strona 1 (tytułowa do kolorowania albo
„This book belongs to…”) i ilustracja instrukcji. `belongs_to_book()` to `kdp-studio
belongs-to`: sama strona FR-14. Grafika powstaje tylko wtedy, gdy jej brakuje, jest
nieaktualna albo użytkownik chce nowej (`redo`, `action: regenerate`); napisy i druk bez
wywołań API robi `front_pages.finalize_front()`. Plany (`--plan`, #90) mówią to samo bez
wywołań API i bez zmian w plikach. Prawa autorskie i stronę 1 bez modelu składa `finalize`.

`front_choice()` sprawdza ustawienia stron wstępnych nowej książki przed pierwszym
wywołaniem API (krok 1 i `generate`).
"""

from __future__ import annotations

import copy
import logging
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, get_args

from kdp_studio.book_input import Resolved, SectionInput
from kdp_studio.config import AppConfig, CopyrightVariant, FirstPage
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.belongs_to import BelongsToMaker, BelongsToOutcome, belongs_to_prompt
from kdp_studio.pipeline.book import (
    fallback_art,
    front_raw_path,
    never_generated,
    plan_front,
    spec_from_manifest,
)
from kdp_studio.pipeline.canva import CANVA_FILE, render_canva_md
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.fonts import missing_chars
from kdp_studio.pipeline.front_matter import (
    INSTRUCTIONS_NAME,
    FrontMatterError,
    copyright_paragraphs,
    fallback_instructions_art,
    front_texts,
    instructions_prompt,
    title_prompt,
)
from kdp_studio.pipeline.manifest import (
    BookStatus,
    FrontKind,
    FrontPage,
    Manifest,
    ManifestWriter,
)
from kdp_studio.pipeline.output import SVG_DIR, write_bytes_atomic
from kdp_studio.pipeline.plan import Estimator, ImageCalls, PlanItem, StepPlan, front_item
from kdp_studio.pipeline.qa import QAChecker, QAResult
from kdp_studio.providers.base import ImageProvider, ProviderError, Usage, VisionProvider
from kdp_studio.services.common import (
    Request,
    book_layout,
    book_session,
    check_book_file,
    check_log_level,
    image_quality,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.errors import BudgetExceededError, DataError, ProviderFailedError
from kdp_studio.services.fonts import check_font, check_glyphs, glyph_problems
from kdp_studio.services.front_pages import FRONT_KINDS, drop_front, finalize_front, front_renderer
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    given_limit,
    image_providers,
    models_of,
    save_limit,
    spent_text,
)
from kdp_studio.services.published import warn_published
from kdp_studio.validation import plural

_log = logging.getLogger(__name__)


# --- Wybór stron wstępnych nowej książki (FR-23) ------------------------------------------------


@dataclass(frozen=True)
class FrontChoice:
    """Ustawienia stron wstępnych (FR-23), sprawdzone przed wywołaniem API."""

    copyright: CopyrightVariant
    owner: str
    instructions: bool
    first_page: FirstPage


def first_page(config: AppConfig, flag: str | None, belongs: bool | None = None) -> FirstPage:
    """Strona 1: `--first-page`, skrót `--belongs-to-page` albo settings.yaml."""
    if belongs is not None:
        return "belongs-to" if belongs else "title"
    page = config.settings.front_matter.first_page if flag is None else flag
    known: dict[str, FirstPage] = {"title": "title", "belongs-to": "belongs-to"}
    if page in known:
        return known[page]
    raise DataError([f"--first-page: dozwolone {', '.join(get_args(FirstPage))} (podano '{page}')"])


def front_choice(
    config: AppConfig,
    market: str,
    copyright_: str | None,
    owner: str | None,
    instructions: bool | None,
    page_one: FirstPage,
) -> FrontChoice:
    """Wariant praw autorskich, właściciel praw, tłumaczenie dla rynku i znaki czcionek:
    brak czegokolwiek to DataError przed pierwszym wywołaniem API (FR-23)."""
    settings = config.settings
    front = settings.front_matter
    given = front.copyright if copyright_ is None else copyright_
    errors: list[str] = []
    variants = get_args(CopyrightVariant)
    known: dict[str, CopyrightVariant] = {"minimal": "minimal", "short": "short", "full": "full"}
    variant: CopyrightVariant = known.get(given, "short")
    if given not in known:
        errors.append(f"--copyright: dozwolone {', '.join(variants)} (podano '{given}')")
    who = (settings.publisher.copyright_owner if owner is None else owner) or ""
    if not who.strip():
        errors.append(
            "brak właściciela praw autorskich do strony praw (FR-23): podaj --copyright-owner "
            '"…" albo publisher.copyright_owner w config/settings.yaml'
        )
    try:
        texts = front_texts(config, market)
    except FrontMatterError as e:
        errors.append(str(e))
    else:
        if not errors:
            body = "".join(copyright_paragraphs(texts, variant, 2026, who))
            body += "".join(texts.instructions.values())
            font = front.text_font_path
            missing = missing_chars(font, body) if font.is_file() else ""
            if missing:
                errors.append(
                    f"czcionka {font.name} (front_matter.text_font) nie ma znaków „{missing}” "
                    f"z tekstów stron wstępnych rynku {market}"
                )
            errors += glyph_problems(config, market, "cover", texts.instructions["heading"])
    if not front.text_font_path.is_file():
        errors.append(f"brak czcionki {front.text_font_path} (front_matter.text_font)")
    if errors:
        raise DataError(errors)
    return FrontChoice(
        copyright=variant,
        owner=who.strip(),
        instructions=front.instructions if instructions is None else instructions,
        first_page=page_one,
    )


# --- Grafika jednej strony wstępnej -------------------------------------------------------------


def belongs_to_blocker(target: Path, manifest: Manifest) -> str | None:
    """Powód, dla którego strony wstępnej z modelem nie da się zrobić: brak gotowych surowych
    grafik stron (układ zapasowy używa pierwszej z nich)."""
    if never_generated(manifest) or fallback_art(target, manifest) is None:
        return f"brak gotowych surowych grafik stron książki: najpierw kdp-studio images {target}"
    return None


def front_prompt(
    config: AppConfig, spec: BookSpec, ideas: BookIdeas, kind: FrontKind
) -> tuple[str, list[str]]:
    """Prompt grafiki strony wstępnej i elementy motywu (dla instrukcji: główna postać)."""
    if kind == "title":
        return title_prompt(spec, config, ideas)
    if kind == "instructions":
        prompt, subject = instructions_prompt(spec, config, ideas)
        return prompt, [subject]
    return belongs_to_prompt(spec, config, ideas)


def _front_qa(
    checker: QAChecker | None, kind: FrontKind, elements: list[str], title: str
) -> Callable[[bytes], tuple[QAResult, Usage]] | None:
    if checker is None or kind == "belongs_to":
        return None
    if kind == "title":
        return lambda png: checker.check_title_page(png, elements, title)
    return lambda png: checker.check_instructions(png, elements[0] if elements else "character")


@dataclass(frozen=True)
class _Front:
    """Wszystko, czego potrzebuje grafika strony wstępnej; dostawcy już opakowani w log."""

    config: AppConfig
    target: Path
    images: ImageProvider
    vision: VisionProvider | None
    quality: str
    costs: CostTracker
    progress: Progress


def _draw_front(
    run: _Front,
    spec: BookSpec,
    writer: ManifestWriter,
    checker: QAChecker | None,
    prompt: str,
    reason: str,
    kind: FrontKind,
    title: str,
) -> bool:
    """Grafika strony wstępnej z modelu albo układ zapasowy (FR-14, FR-23); False, gdy się nie
    udała. ProviderError z fatal=True przechodzi wyżej."""
    config, target, images = run.config, run.target, run.images
    info = FRONT_KINDS[kind]
    front = writer.front_page(kind)
    assert front is not None
    for path in (target / f"{info.name}.png", target / SVG_DIR / f"{info.name}.svg"):
        path.unlink(missing_ok=True)  # nieaktualna strona nie może trafić do Canvy
    front_raw_path(target, info.name).unlink(missing_ok=True)
    run.progress.info(f"{info.label} ({reason}): grafika z motywem książki…")
    maker = BelongsToMaker(
        provider=images,
        book_dir=target,
        aspect=config.formats[spec.format].aspect,
        quality=run.quality,
        renderer=front_renderer(config, spec, target, kind, title),
        elements=front.elements,
        qa=checker,
        over_budget=run.costs.over_budget,
        name=info.name,
        idea=info.idea,
        qa_check=_front_qa(checker, kind, front.elements, title),
        box_label=info.box_label,
    )
    fallback: tuple[str, Path] | None
    with tempfile.TemporaryDirectory(prefix="kdp-studio-front-") as tmp:
        if kind == "instructions":
            svg = config.settings.instructions.fallback_art_path
            fallback = (svg.name, fallback_instructions_art(svg, Path(tmp) / "fallback.png"))
        else:
            fallback = fallback_art(target, writer.manifest)
        outcome = maker.make(prompt, fallback)
    cost = run.costs.add("images", images.model, outcome.usage)
    if checker is not None:
        cost += run.costs.add("qa", checker.vision.model, outcome.qa_usage)
    writer.record_front_raw(
        outcome,
        provider=images.name,
        model=images.model,
        quality=run.quality,
        cost_usd=cost,
        kind=kind,
    )
    _report_front(outcome, cost, info.name, run.progress)
    return outcome.status == "ok"


def _report_front(outcome: BelongsToOutcome, cost: float, name: str, progress: Progress) -> None:
    for rejected in outcome.rejected:
        issues = "; ".join(f"{i.criterion}: {i.detail}" for i in rejected.issues)
        progress.info(f"  odrzucona próba {rejected.attempt}: {issues}")
    tries = plural(outcome.attempts, "próba", "próby", "prób")
    if outcome.status == "failed":
        line = f"nieudana: {outcome.error}"
    elif outcome.layout == "frame":
        line = f"ok, ramka ({tries}, {outcome.duration_s:.1f} s)"
    else:
        line = (
            f"ok, układ zapasowy: grafika {outcome.fallback_source} i napis pod nią "
            f"({tries} bez udanej grafiki z modelu)"
        )
    progress.info(f"{name}: {line}, {format_usd(cost)}")
    log_event(
        _log,
        logging.INFO,
        "front_raw",
        name=name,
        status=outcome.status,
        layout=outcome.layout,
        fallback_source=outcome.fallback_source,
        attempts=outcome.attempts,
        duration_s=round(outcome.duration_s, 2),
        error=outcome.error,
        rejected=[
            {"attempt": r.attempt, "issues": [f"{i.criterion}: {i.detail}" for i in r.issues]}
            for r in outcome.rejected
        ],
        cost_usd=round(cost, 6),
    )


@dataclass(frozen=True)
class _Stop:
    """Limit kosztu albo błąd krytyczny dostawcy: dalsze strony nie powstają."""

    errors: list[str]
    budget: bool


def _make_front_page(
    run: _Front, writer: ManifestWriter, ideas: BookIdeas, kind: FrontKind
) -> _Stop | None:
    """Grafika strony wstępnej z modelu, gdy jej brakuje albo jest nieaktualna, potem napisy
    i kontrola druku. None: strona zrobiona albo nieudana (status w manifeście)."""
    config, target, costs, progress = run.config, run.target, run.costs, run.progress
    info = FRONT_KINDS[kind]
    spec = spec_from_manifest(writer.manifest)
    title = ideas.book.title
    prompt, elements = front_prompt(config, spec, ideas, kind)
    front = writer.front_page(kind)
    if front is None:
        front = FrontPage(
            name=info.name,
            provider=run.images.name,
            model=run.images.model,
            prompt=prompt,
            elements=elements,
        )
        writer.set_front(front, kind)
        progress.info(
            f"{info.label}: nowy wpis w manifeście (elementy motywu: {', '.join(elements) or '-'})."
        )
    front.elements = elements
    reason = plan_front(target, front, prompt, info.name)
    if reason is not None:
        if costs.over_budget():
            message = (
                f"przekroczony limit kosztu książki {format_usd(costs.limit_usd)} "
                f"({spent_text(costs)}), pominięto {info.name}"
            )
            writer.update_status(budget_error=message)
            return _Stop(
                [message, f"z wyższym limitem: kdp-studio {info.command} {target} --max-cost …"],
                budget=True,
            )
        checker = None if run.vision is None else QAChecker(run.vision, spec, config, ideas)
        try:
            _draw_front(run, spec, writer, checker, prompt, reason, kind, title)
        except ProviderError as e:
            writer.update_status(str(e))
            return _Stop(
                [str(e), f"po usunięciu przyczyny: kdp-studio {info.command} {target}"],
                budget=False,
            )
    _, geometry = book_layout(config, spec)
    rendered = finalize_front(config, spec, writer, target, geometry, progress, kind, title)
    if reason is None and not rendered:
        progress.info(f"{info.name} jest aktualna, nic do zrobienia.")
    return None


def refresh_canva(target: Path, manifest: Manifest, title: str, progress: Progress) -> None:
    """Po kroku 3 (jest canva.md) instrukcja składania odświeża się z manifestu."""
    canva = target / CANVA_FILE
    if canva.is_file():
        write_bytes_atomic(canva, render_canva_md(manifest, title).encode("utf-8"))
        progress.info(f"Odświeżono instrukcję składania w Canvie: {canva}")


@dataclass(frozen=True)
class FrontMatterResult:
    status: BookStatus
    pages: list[str]  # strony wstępne z modelem w tym kroku
    failed: list[str]  # strony wstępne bez gotowego pliku
    cost_usd: float  # koszt tego uruchomienia
    errors: list[str] = field(default_factory=list)  # błąd krytyczny albo limit, z podpowiedzią
    fatal: bool = False  # błąd krytyczny dostawcy (w CLI kod 4)
    budget_exceeded: bool = False  # limit kosztu książki (kod 3)

    @property
    def complete(self) -> bool:
        return not self.failed and not self.errors


def _result(
    writer: ManifestWriter,
    kinds: Sequence[FrontKind],
    costs: CostTracker,
    spent: float,
    progress: Progress,
    stop: _Stop | None = None,
) -> FrontMatterResult:
    names = [FRONT_KINDS[kind].name for kind in kinds]
    cost = costs.spent - spent
    if stop is not None:
        return FrontMatterResult(
            status=writer.manifest.status,
            pages=names,
            failed=[],
            cost_usd=cost,
            errors=stop.errors,
            fatal=not stop.budget,
            budget_exceeded=stop.budget,
        )
    status = writer.update_status()
    progress.info(f"Manifest: {writer.path} (status: {status})")
    failed = [
        page
        for kind in kinds
        if (page := writer.front_page(kind)) is not None and page.status != "ok"
    ]
    for page in failed:
        warn(progress, [f"nieudana strona {page.name}: {page.error}"])
    return FrontMatterResult(
        status=status, pages=names, failed=[page.name for page in failed], cost_usd=cost
    )


def set_first_page(
    writer: ManifestWriter, target: Path, page_one: FirstPage, progress: Progress
) -> None:
    """Strona 1 to tytułowa albo FR-14 (FR-23): druga z nich znika z książki."""
    writer.manifest.input.first_page = page_one
    other: FrontKind = "title" if page_one == "belongs-to" else "belongs_to"
    if drop_front(writer, target, other):
        progress.info(f"Strona 1: {page_one}; usunięto {FRONT_KINDS[other].name}.png z książki.")
    writer.save()


def set_instructions(
    writer: ManifestWriter, target: Path, instructions: bool, progress: Progress
) -> None:
    """Instrukcja z pustą stroną za nią albo bez: 4 albo 2 strony wstępne (FR-23)."""
    manifest = writer.manifest
    manifest.input.instructions = instructions
    pages = 4 if instructions else 2
    if manifest.input.front_matter_pages != pages:
        progress.info(
            f"Strony wstępne: {pages} (instrukcja {'tak' if instructions else 'nie'}); "
            "finalize przeliczy marginesy stron, jeśli zmienił się grzbiet."
        )
    manifest.input.front_matter_pages = pages
    if not instructions and drop_front(writer, target, "instructions"):
        progress.info(f"Usunięto {INSTRUCTIONS_NAME}.png z książki.")
    writer.save()


def front_kinds(choice: FrontChoice) -> list[FrontKind]:
    """Strony wstępne z modelem: strona 1 i, gdy jest, ilustracja instrukcji."""
    kinds: list[FrontKind] = ["title" if choice.first_page == "title" else "belongs_to"]
    if choice.instructions:
        kinds.append("instructions")
    return kinds


def mark_redo(writer: ManifestWriter, kinds: Sequence[FrontKind]) -> list[str]:
    """`front-matter --redo`: nowe grafiki stron wstępnych, jak `action: regenerate`."""
    marked = []
    for kind in kinds:
        page = writer.front_page(kind)
        if page is not None and page.layout != "text_only":
            page.action = "regenerate"
            marked.append(page.name)
    return marked


def front_matter_step(
    config: AppConfig,
    target: Path,
    images: ImageProvider,
    vision: VisionProvider | None,
    quality: str,
    costs: CostTracker,
    progress: Progress,
    *,
    choice: FrontChoice,
    refresh: bool,
    redo: bool = False,
) -> FrontMatterResult:
    """Strony wstępne z modelem (FR-23) bez blokady i pomiaru czasu: w `generate` to jeden
    z kroków pod wspólną blokadą. `refresh`: odśwież canva.md, gdy już jest."""
    spent = costs.spent
    writer = open_book(target)
    ideas = load_book_ideas(target)
    warn_published(progress, writer.manifest, ideas.book)
    if choice.first_page == "title":  # tytuł znany dopiero po pomysłach; litery przed API
        check_glyphs(config, writer.manifest.input.market, "cover", ideas.book.title)
    set_first_page(writer, target, choice.first_page, progress)
    set_instructions(writer, target, choice.instructions, progress)
    kinds = front_kinds(choice)
    if redo and mark_redo(writer, kinds):
        writer.save()
    run = _Front(config, target, images, vision, quality, costs, progress)
    for kind in kinds:
        stop = _make_front_page(run, writer, ideas, kind)
        if stop is not None:
            return _result(writer, kinds, costs, spent, progress, stop)
    if refresh:
        refresh_canva(target, writer.manifest, ideas.book.title, progress)
    return _result(writer, kinds, costs, spent, progress)


def belongs_to_step(
    config: AppConfig,
    target: Path,
    images: ImageProvider,
    vision: VisionProvider | None,
    quality: str,
    costs: CostTracker,
    progress: Progress,
) -> FrontMatterResult:
    """Cała strona „This book belongs to…” (FR-14): ramka z modelu, gdy jej brakuje albo jest
    nieaktualna, potem napis i kontrola druku. Zmiana napisu czy czcionki nie kosztuje grafiki.
    W książce ze stronami FR-23 to strona 1 zamiast tytułowej (`--first-page belongs-to`)."""
    spent = costs.spent
    writer = open_book(target)
    ideas = load_book_ideas(target)
    warn_published(progress, writer.manifest, ideas.book)
    if writer.manifest.input.first_page is not None:
        set_first_page(writer, target, "belongs-to", progress)
    run = _Front(config, target, images, vision, quality, costs, progress)
    stop = _make_front_page(run, writer, ideas, "belongs_to")
    if stop is None:
        refresh_canva(target, writer.manifest, ideas.book.title, progress)
    return _result(writer, ["belongs_to"], costs, spent, progress, stop)


def front_retries(config: AppConfig, kind: FrontKind) -> int:
    settings = config.settings
    if kind == "title":
        return settings.title_page.max_retries
    if kind == "instructions":
        return settings.instructions.max_retries
    return settings.belongs_to_page.max_retries


def _plan(
    config: AppConfig,
    step: str,
    target: Path,
    manifest: Manifest,
    kinds: Sequence[FrontKind],
    quality: str,
    qa: bool,
    book_limit_usd: float,
    redo: bool = False,
) -> StepPlan:
    """Plan stron wstępnych z modelem (`--plan`): grafika tylko tam, gdzie `plan_front()`
    mówi, że jej brakuje albo jest nieaktualna; napisy i strony bez modelu nie kosztują."""
    settings = config.settings
    models = settings.models
    vision = models.vision if qa else None
    models_used = [m for m in (models.image, vision) if m is not None]
    limit = cost_limit(config, book_limit_usd, models_used)
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    calls = ImageCalls(estimator, models.image, quality, vision)
    spec = spec_from_manifest(manifest)
    ideas = load_book_ideas(target)
    copy_writer = ManifestWriter(target, copy.deepcopy(manifest), save=False)
    if redo:
        mark_redo(copy_writer, kinds)
    items: list[PlanItem] = []
    notes: list[str] = []
    for kind in kinds:
        info = FRONT_KINDS[kind]
        prompt, _ = front_prompt(config, spec, ideas, kind)
        front = copy_writer.front_page(kind)
        reason = "brak grafiki" if front is None else plan_front(target, front, prompt, info.name)
        if reason is None:
            notes.append(f"{info.name}: grafika aktualna, napis bez wywołań API")
        else:
            items.append(front_item(calls, info.name, reason, front_retries(config, kind)))
    if step == "front-matter":  # strona 1 i instrukcja według wyboru, reszta znika
        dropped = [copy_writer.front_page(k) for k in FRONT_KINDS if k not in kinds]
        notes += [f"{page.name}.png zniknie z książki" for page in dropped if page is not None]
    return StepPlan(
        step=step,
        book=str(target),
        items=items,
        notes=notes,
        book_cost_usd=manifest.cost_usd,
        limit_usd=limit,
    )


# --- Usługi dla CLI i UI --------------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class FrontMatterRequest(Request):
    """Z `values` liczą się `first_page`, `instructions`, `copyright`, `copyright_owner`,
    sekcja `front_matter` (`qa`, `image_quality`, `max_cost`) i `log_level`; niepodane bierze
    z manifestu książki, a potem z settings.yaml. `redo`: nowe grafiki także aktualnych stron."""

    book: Path
    redo: bool = False


@dataclass(frozen=True)
class _FrontSetup:
    config: AppConfig  # już dla rynku książki (napis i czcionki, FR-19)
    writer: ManifestWriter
    resolved: Resolved
    choice: FrontChoice
    section: SectionInput
    quality: str
    qa: bool
    given: float | None  # limit podany w tym uruchomieniu (zostaje limitem książki)
    limit: float  # limit kosztu kroku (FR-10, #128)


def _front_setup(config: AppConfig, request: FrontMatterRequest) -> _FrontSetup:
    """Kontrole bez wywołań API, wspólne dla kroku i planu."""
    resolved = request.resolve(config)
    inp = resolved.input
    section = inp.front_matter or SectionInput()
    check_log_level(config, inp.log_level)
    target = request.book
    writer = open_book(target)
    manifest = writer.manifest
    check_book_file(resolved, manifest)
    market = manifest.input.market
    config = config.for_market(market)

    def given(key: str, value: Any) -> Any:
        """Flaga albo plik, potem wartość książki z manifestu, potem settings.yaml."""
        return value if resolved.given(key) else None

    page_one = first_page(config, given("first_page", inp.first_page) or manifest.input.first_page)
    chosen = given("instructions", inp.instructions)
    if chosen is None:
        saved = manifest.input.instructions
        chosen = config.settings.front_matter.instructions if saved is None else saved
    variant = given("copyright", inp.copyright) or manifest.input.copyright
    choice = front_choice(
        config,
        market,
        variant,
        given("copyright_owner", inp.copyright_owner) or manifest.input.copyright_owner,
        chosen,
        page_one,
    )
    if page_one == "belongs-to":
        check_font(config)
        check_glyphs(config, market, "belongs_to")
    else:
        check_glyphs(config, market, "cover", load_book_ideas(target).book.title)
    blocker = belongs_to_blocker(target, manifest)
    if blocker is not None:
        raise DataError([blocker])
    quality = image_quality(config, section.image_quality)
    limit_given = given_limit(resolved, "front_matter")
    limit = book_limit(config, manifest, limit_given, "front_matter")
    return _FrontSetup(
        config, writer, resolved, choice, section, quality, bool(section.qa), limit_given, limit
    )


def front_matter_book(
    config: AppConfig,
    request: FrontMatterRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> FrontMatterResult:
    """Strony wstępne z modelem pod blokadą książki. Błąd krytyczny dostawcy i limit kosztu
    to wyjątki po zapisaniu manifestu; nieudana strona to wynik z `complete` False."""
    setup = _front_setup(config, request)
    resolved = setup.resolved
    if resolved.file is not None:
        progress.info(f"Plik parametrów książki: {resolved.file.path}")
    level = check_log_level(config, resolved.input.log_level)
    manifest = setup.writer.manifest
    target = request.book
    images, vision = image_providers(
        setup.config, manifest.input.format, manifest.providers.image.provider, setup.qa, factory
    )
    costs = cost_tracker(setup.config, setup.limit, models_of(images, vision), manifest.cost_usd)
    choice = setup.choice
    with book_session(target, level):
        with run_step(progress, StepTimer(), "front-matter", costs):
            writer = open_book(target)
            save_limit(setup.config, writer, setup.given, progress, "front_matter")
            writer.manifest.input.copyright = choice.copyright
            writer.manifest.input.copyright_owner = choice.owner
            writer.save()
            result = front_matter_step(
                setup.config,
                target,
                images,
                vision,
                setup.quality,
                costs,
                progress,
                choice=choice,
                refresh=True,
                redo=request.redo,
            )
        if result.fatal:
            raise ProviderFailedError(result.errors)
        if result.budget_exceeded:
            raise BudgetExceededError(result.errors)
    if (target / CANVA_FILE).is_file():
        progress.info(f"Prawa autorskie i strony bez modelu: kdp-studio finalize {target}")
    return result


def front_matter_plan(config: AppConfig, request: FrontMatterRequest) -> StepPlan:
    """Plan stron wstępnych (#90): te same kontrole co krok, bez wywołań API i bez zapisu."""
    setup = _front_setup(config, request)
    return _plan(
        setup.config,
        "front-matter",
        request.book,
        setup.writer.manifest,
        front_kinds(setup.choice),
        setup.quality,
        setup.qa,
        setup.limit,
        request.redo,
    )


@dataclass(frozen=True, kw_only=True)
class BelongsToRequest(Request):
    """Z `values` liczą się sekcja `belongs_to` (`qa`, `image_quality`, `max_cost`)
    i `log_level`."""

    book: Path


@dataclass(frozen=True)
class _BelongsSetup:
    config: AppConfig
    writer: ManifestWriter
    resolved: Resolved
    section: SectionInput
    quality: str
    qa: bool
    given: float | None
    limit: float


def _belongs_setup(config: AppConfig, request: BelongsToRequest) -> _BelongsSetup:
    resolved = request.resolve(config)
    section = resolved.input.belongs_to or SectionInput()
    check_log_level(config, resolved.input.log_level)
    writer = open_book(request.book)
    check_book_file(resolved, writer.manifest)
    config = config.for_market(writer.manifest.input.market)  # napis i czcionka rynku (FR-19)
    check_font(config)
    check_glyphs(config, writer.manifest.input.market, "belongs_to")
    blocker = belongs_to_blocker(request.book, writer.manifest)
    if blocker is not None:
        raise DataError([blocker])
    quality = image_quality(config, section.image_quality)
    given = given_limit(resolved, "belongs_to")
    limit = book_limit(config, writer.manifest, given, "belongs_to")
    return _BelongsSetup(config, writer, resolved, section, quality, bool(section.qa), given, limit)


def belongs_to_book(
    config: AppConfig,
    request: BelongsToRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> FrontMatterResult:
    """Strona FR-14 pod blokadą książki; wyjątki jak w `front_matter_book()`."""
    setup = _belongs_setup(config, request)
    if setup.resolved.file is not None:
        progress.info(f"Plik parametrów książki: {setup.resolved.file.path}")
    level = check_log_level(config, setup.resolved.input.log_level)
    manifest = setup.writer.manifest
    images, vision = image_providers(
        setup.config, manifest.input.format, manifest.providers.image.provider, setup.qa, factory
    )
    costs = cost_tracker(setup.config, setup.limit, models_of(images, vision), manifest.cost_usd)
    with book_session(request.book, level):
        save_limit(setup.config, open_book(request.book), setup.given, progress, "belongs_to")
        with run_step(progress, StepTimer(), "belongs-to", costs):
            result = belongs_to_step(
                setup.config, request.book, images, vision, setup.quality, costs, progress
            )
        if result.fatal:
            raise ProviderFailedError(result.errors)
        if result.budget_exceeded:
            raise BudgetExceededError(result.errors)
    return result


def belongs_to_plan(config: AppConfig, request: BelongsToRequest) -> StepPlan:
    setup = _belongs_setup(config, request)
    return _plan(
        setup.config,
        "belongs-to",
        request.book,
        setup.writer.manifest,
        ["belongs_to"],
        setup.quality,
        setup.qa,
        setup.limit,
    )


def remove_belongs_to(config: AppConfig, request: BelongsToRequest, progress: Progress) -> bool:
    """`belongs-to --remove`: strona znika z książki i z canva.md, surowa grafika zostaje.
    False: książka jej nie miała."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    target = request.book
    with book_session(target, level):
        writer = open_book(target)
        if not drop_front(writer, target, "belongs_to"):
            progress.info("Książka nie ma strony „This book belongs to…”, nic do usunięcia.")
            return False
        progress.info(
            f"Usunięto stronę „This book belongs to…” ({FRONT_KINDS['belongs_to'].name}.png i "
            f"wpis w manifeście); surowa grafika zostaje w {front_raw_path(target)}."
        )
        refresh_canva(target, writer.manifest, load_book_ideas(target).book.title, progress)
        status = writer.update_status()
        progress.info(f"Manifest: {writer.path} (status: {status})")
    return True


@dataclass(frozen=True)
class RemoveBelongsToResult:
    removed: bool  # False: książka nie miała tej strony

    @property
    def complete(self) -> bool:
        return True


def remove_belongs_to_step(
    config: AppConfig, request: BelongsToRequest, progress: Progress
) -> RemoveBelongsToResult:
    """`remove_belongs_to()` z wynikiem dla procesu kroku UI (FR-25, UI-7)."""
    return RemoveBelongsToResult(remove_belongs_to(config, request, progress))
