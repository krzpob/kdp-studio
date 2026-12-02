"""Usługa `images` (FR-17 krok 2, FR-05, FR-07, FR-10): surowe grafiki stron.

Robi brakującą pracę: strony bez grafiki, nieudane, ze zmienionym promptem, z `action:
regenerate` i wskazane w `redo` (`images --redo`, #89). `images_plan()` mówi to samo bez
wywołań API i bez zmian w plikach (`--plan`, #90), a UI pokazuje z niego koszt przed
potwierdzeniem (FR-25, UI-4).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from kdp_studio.book_input import Resolved
from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, PagePrompt
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.belongs_to import FRONT_NAME
from kdp_studio.pipeline.book import (
    BookError,
    check_assignment,
    find_page,
    load_ideas,
    never_generated,
    plan_images,
    spec_from_manifest,
    sync_order,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.manifest import (
    MANIFEST_FILE,
    BookStatus,
    ImageProviderInfo,
    Manifest,
    ProviderInfo,
)
from kdp_studio.pipeline.output import (
    IDEAS_FILE,
    PROMPTS_FILE,
    RAW_DIR,
    REJECTED_DIR,
    SVG_DIR,
    write_json_atomic,
)
from kdp_studio.pipeline.plan import Estimator, ImageCalls, StepPlan
from kdp_studio.pipeline.plan import images_plan as images_plan_items
from kdp_studio.pipeline.postprocess import PagePostprocessor
from kdp_studio.pipeline.prompts import PromptBuilder
from kdp_studio.pipeline.protected import book_names, ideas_problems
from kdp_studio.pipeline.qa import QAChecker
from kdp_studio.pipeline.worker import PageJob, PageOutcome, PageWorker, ReservePool
from kdp_studio.providers.base import ImageProvider, VisionProvider
from kdp_studio.services.common import (
    Request,
    book_layout,
    book_session,
    check_book_file,
    check_log_level,
    concurrency,
    image_quality,
    open_book,
)
from kdp_studio.services.errors import BudgetExceededError, DataError, ProviderFailedError
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    cost_limit,
    cost_tracker,
    image_providers,
    models_of,
    spent_text,
)
from kdp_studio.validation import plural

_log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class ImagesRequest(Request):
    """Z `values` liczą się `concurrency`, `image_provider`, `image_quality`, `qa`, `max_cost`
    i `log_level`. `redo`: strony z nową grafiką z tego samego pomysłu (numer albo nazwa,
    np. `7` albo `page_07`); to samo co `action: regenerate` w manifeście."""

    book: Path
    redo: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ImagesResult:
    status: BookStatus
    planned: list[str]  # strony w kolejce tego uruchomienia
    ok: list[str]  # strony z nową grafiką
    failed: list[str]
    rejected: int  # grafiki odrzucone przez QA
    cost_usd: float  # koszt tego uruchomienia
    errors: list[str] = field(default_factory=list)  # błąd krytyczny albo limit, z podpowiedzią
    fatal: bool = False  # błąd krytyczny dostawcy (w CLI kod 4)
    budget_exceeded: bool = False  # limit kosztu książki (kod 3)

    @property
    def complete(self) -> bool:
        return not self.failed and not self.errors


@dataclass(frozen=True)
class _Setup:
    workers: int
    quality: str
    qa: bool
    redo: list[int]


def _setup(
    config: AppConfig, request: ImagesRequest, resolved: Resolved, manifest: Manifest
) -> _Setup:
    """Kontrole bez wywołań API, wspólne dla kroku i planu."""
    inp = resolved.input
    workers = concurrency(config, inp.concurrency)
    quality = image_quality(config, inp.image_quality)
    check_book_file(resolved, manifest)
    return _Setup(workers, quality, bool(inp.qa), redo_pages(request.redo, manifest))


def redo_pages(refs: Sequence[str], manifest: Manifest) -> list[int]:
    """Numery stron z `--redo`; nieznana strona to błąd, zanim cokolwiek się zmieni."""
    found = {ref: find_page(manifest, ref) for ref in dict.fromkeys(refs)}
    unknown = [ref for ref, page in found.items() if page is None]
    if unknown:
        raise DataError(
            [
                f"--redo: nie ma stron {', '.join(unknown)} (książka ma strony od "
                f"{manifest.pages[0].name} do {manifest.pages[-1].name})"
            ]
        )
    return sorted({page.page for page in found.values() if page is not None})


def images_book(
    config: AppConfig,
    request: ImagesRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> ImagesResult:
    """Cały krok 2 pod blokadą książki. Błąd krytyczny dostawcy i limit kosztu to wyjątki
    po zapisaniu manifestu; nieudane strony to wynik z `complete` False."""
    resolved = request.resolve(config)
    if resolved.file is not None:
        progress.info(f"Plik parametrów książki: {resolved.file.path}")
    level = check_log_level(config, resolved.input.log_level)
    writer = open_book(request.book)
    setup = _setup(config, request, resolved, writer.manifest)
    images, vision = image_providers(
        config,
        writer.manifest.input.format,
        resolved.input.image_provider,
        setup.qa,
        factory,
    )
    costs = cost_tracker(
        config, resolved.input.max_cost, models_of(images, vision), writer.manifest.cost_usd
    )
    with book_session(request.book, level):
        with run_step(progress, StepTimer(), "images", costs):
            result = images_step(
                config,
                request.book,
                images,
                vision,
                setup.workers,
                setup.quality,
                costs,
                progress,
                setup.redo,
            )
        if result.fatal:
            raise ProviderFailedError(result.errors)
        if result.budget_exceeded:
            raise BudgetExceededError(result.errors)
    return result


def images_plan(config: AppConfig, request: ImagesRequest) -> StepPlan:
    """Plan kroku 2 z szacowanym kosztem (#90): te same kontrole co krok, bez wywołań API,
    bez blokady i bez zmian w plikach (`--redo` oznacza strony tylko w kopii manifestu)."""
    resolved = request.resolve(config)
    check_log_level(config, resolved.input.log_level)
    manifest = open_book(request.book).manifest
    setup = _setup(config, request, resolved, manifest)
    settings = config.settings
    models = settings.models
    vision = models.vision if setup.qa else None
    limit = cost_limit(
        config, resolved.input.max_cost, [m for m in (models.image, vision) if m is not None]
    )
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    ideas = _checked_ideas(config, request.book, manifest)
    prompts = PromptBuilder(spec_from_manifest(manifest), config).build(ideas)
    items, notes = images_plan_items(
        request.book,
        manifest,
        ideas,
        prompts,
        setup.redo,
        ImageCalls(estimator, models.image, setup.quality, vision),
        settings.qa_max_retries,
        settings.qa_max_ideas,
    )
    return StepPlan(
        step="images",
        book=str(request.book),
        items=items,
        notes=notes,
        book_cost_usd=manifest.cost_usd,
        limit_usd=limit,
    )


def _checked_ideas(config: AppConfig, target: Path, manifest: Manifest) -> BookIdeas:
    """Pomysły i przypisanie stron sprawdzone jak przed pierwszą grafiką (FR-17)."""
    try:
        ideas = load_ideas(target)
    except BookError as e:
        raise DataError(e.errors) from e
    check = manifest.model_copy(deep=True)
    if never_generated(check):
        sync_order(check, ideas)
    errors = check_assignment(check, ideas)
    if errors:
        raise DataError(errors)
    # FR-21: ręcznie poprawiony ideas.json i gotowe prompty stron, przed pierwszą grafiką.
    spec = spec_from_manifest(manifest)
    names = book_names(config, spec, ideas.theme_check)
    assigned = {page.idea_id for page in check.pages}
    problems = ideas_problems(names, ideas, assigned)
    builder = PromptBuilder(spec, config)
    problems += [
        f"{idea.id}: prompt obrazu: {problem.removeprefix('prompt: ')}"
        for idea in ideas.pages
        if idea.id in assigned
        for problem in names.names.problems([("prompt", builder.page_prompt(idea).prompt)])
    ]
    if problems:
        raise DataError(
            [f"{IDEAS_FILE}: chroniona nazwa: {problem}" for problem in dict.fromkeys(problems)]
            + [f"popraw {target / IDEAS_FILE} i ponów images (FR-21)"]
        )
    return ideas


def _clean_reserve(
    config: AppConfig, manifest: Manifest, ideas: BookIdeas, reserve: Sequence[PagePrompt]
) -> tuple[list[PagePrompt], list[str]]:
    """Zapas QA bez pomysłów z chronioną nazwą (FR-21: bez weryfikacji pomysłów zostają na
    końcu zapasu i nie dostają strony)."""
    names = book_names(config, spec_from_manifest(manifest), ideas.theme_check)
    by_id = {idea.id: idea for idea in ideas.pages}
    skipped = [
        p.idea_id for p in reserve if p.idea_id in by_id and names.idea_problems(by_id[p.idea_id])
    ]
    return [p for p in reserve if p.idea_id not in skipped], skipped


def replaced_scenes(
    jobs: Sequence[PageJob], outcomes: Sequence[PageOutcome], ideas: BookIdeas
) -> list[str]:
    """Strony, na których QA zastąpiło scenę użytkownika wymyśloną (FR-26).

    Także nieudane: manifest ma już zapasowy pomysł, więc następne `images` rysowałoby jego.
    """
    user = {idea.id for idea in ideas.pages if idea.source == "user"}
    planned = {job.page: job.idea_id for job in jobs}
    return [
        f"{o.name}: QA odrzuciło Twoją scenę {planned[o.page]}, strona ma teraz scenę "
        f"{o.idea_id} wymyśloną przez model. Aby wrócić do swojej, popraw ją w {IDEAS_FILE}, "
        f'ustaw tej stronie "idea_id": "{planned[o.page]}" w {MANIFEST_FILE} i ponów images'
        for o in outcomes
        if planned[o.page] in user and o.idea_id not in user
    ]


def images_step(
    config: AppConfig,
    target: Path,
    images: ImageProvider,
    vision: VisionProvider | None,
    workers: int,
    quality: str,
    costs: CostTracker,
    progress: Progress,
    redo: Sequence[int] = (),
) -> ImagesResult:
    """Surowe grafiki stron, których brakuje albo które trzeba wygenerować ponownie.

    Bez blokady i pomiaru czasu: w `generate` to jeden z kroków pod wspólną blokadą. Strony
    `redo` (numery) dostają najpierw `action: regenerate`, zapisane przed pierwszą grafiką.
    """
    settings = config.settings
    writer = open_book(target)
    manifest = writer.manifest
    spec = spec_from_manifest(manifest)
    ideas = _checked_ideas(config, target, manifest)
    if never_generated(manifest):
        sync_order(manifest, ideas)
    if redo:
        writer.mark_regenerate(redo)
        log_event(_log, logging.INFO, "pages_redo", pages=[writer.page(n).name for n in redo])

    prompts = PromptBuilder(spec, config).build(ideas)
    write_json_atomic(target / PROMPTS_FILE, prompts)
    plan = plan_images(target, manifest, ideas, prompts)
    for number, digest in plan.edited:
        writer.mark_edited(number, digest)
        progress.info(f"{writer.page(number).name}: własna wersja surowej grafiki, zostaje.")
        log_event(_log, logging.INFO, "user_edit", page=number)

    aspect = config.formats[spec.format].aspect
    manifest.input.concurrency = workers
    manifest.input.qa = vision is not None
    manifest.providers.image = ImageProviderInfo(
        provider=images.name, model=images.model, quality=quality, aspect=aspect
    )
    manifest.providers.vision = (
        None if vision is None else ProviderInfo(provider=vision.name, model=vision.model)
    )
    jobs = plan.jobs
    if not jobs:
        status = writer.update_status()
        progress.info(f"Surowe grafiki są aktualne, nic do zrobienia (status: {status}).")
        return ImagesResult(status, [], [], [], 0, 0.0)

    for job in jobs:  # nieaktualne gotowe strony nie mogą trafić do Canvy
        (target / f"{job.name}.png").unlink(missing_ok=True)
        (target / SVG_DIR / f"{job.name}.svg").unlink(missing_ok=True)
    reasons: dict[str, int] = {}
    for reason in plan.reasons.values():
        reasons[reason] = reasons.get(reason, 0) + 1
    log_event(
        _log,
        logging.INFO,
        "images_plan",
        pages=[job.name for job in jobs],
        reasons=reasons,
        quality=quality,
        concurrency=workers,
        qa=vision is not None,
    )
    progress.info(
        f"Generuję {plural(len(jobs), 'grafikę', 'grafiki', 'grafik')} ({images.name}, "
        f"{images.model}, jakość {quality}, równolegle {workers}): "
        + ", ".join(f"{reason} {count}" for reason, count in reasons.items())
        + "…"
    )
    reserve, protected = _clean_reserve(config, manifest, ideas, plan.reserve)
    if protected:
        progress.info(
            f"Zapasowe pomysły z chronioną nazwą pominięte (FR-21): {', '.join(protected)}."
        )
    if vision is None and ideas.theme_check is not None:
        warn(
            progress,
            [
                f"temat zawierał chronioną nazwę ({', '.join(ideas.theme_check.names)}), a QA "
                "jest wyłączone: bez --qa nikt nie sprawdzi, czy rysunki nie przypominają "
                "chronionej postaci"
            ],
        )
    pool = ReservePool(reserve)
    checker = preview = None
    if vision is not None:
        checker = QAChecker(vision, spec, config, ideas)
        _, geometry = book_layout(config, spec)
        preview = PagePostprocessor(
            book_dir=target, geometry=geometry, params=config.ages[spec.age].postprocess
        )
        progress.info(
            f"Kontrola jakości: {vision.name}, {vision.model}; najwyżej "
            f"{plural(settings.qa_max_retries, 'ponowienie', 'ponowienia', 'ponowień')} "
            f"pomysłu, potem zapasowy (do {settings.qa_max_ideas} pomysłów na stronę), "
            f"zapasowe pomysły: {pool.remaining}."
        )
    done = 0
    progress.info(
        f"Limit kosztu książki: {format_usd(costs.limit_usd)} "
        f"(wydano dotąd {format_usd(costs.total)})."
    )

    def spend(outcome: PageOutcome) -> None:
        """W wątku workera, przed następną stroną: koszt liczy się do limitu od razu."""
        costs.add("images", images.model, outcome.usage)
        if vision is not None:
            costs.add("qa", vision.model, outcome.qa_usage)

    def report(outcome: PageOutcome, advance: Callable[[], None]) -> None:
        nonlocal done
        done += 1
        cost = costs.cost(images.model, outcome.usage)
        if vision is not None:
            cost += costs.cost(vision.model, outcome.qa_usage)
        log_event(
            _log,
            logging.INFO,
            "page_raw",
            page=outcome.page,
            name=outcome.name,
            idea_id=outcome.idea_id,
            status=outcome.status,
            duration_s=round(outcome.duration_s, 2),
            attempts=outcome.attempts,
            error=outcome.error,
            input_tokens=outcome.usage.input_tokens,
            output_tokens=outcome.usage.output_tokens,
            cost_usd=round(cost, 6),
        )
        for rejected in outcome.rejected:
            log_event(
                _log,
                logging.INFO,
                "qa_rejected",
                page=outcome.page,
                attempt=rejected.attempt,
                idea_id=rejected.idea_id,
                issues=[f"{i.criterion}: {i.detail}" for i in rejected.issues],
            )
        if outcome.status == "ok":
            line = f"{outcome.name}: ok ({outcome.duration_s:.1f} s)"
            if outcome.rejected:
                line += (
                    f", {plural(outcome.attempts, 'próba', 'próby', 'prób')}, "
                    f"użyto {outcome.idea_id}"
                )
        else:
            line = f"{outcome.name}: nieudana: {outcome.error}"
        progress.info(f"[{done}/{len(jobs)}] {line}, {format_usd(cost)}")
        for rejected in outcome.rejected:
            issues = "; ".join(f"{i.criterion}: {i.detail}" for i in rejected.issues)
            progress.info(f"  QA odrzuciło próbę {rejected.attempt} ({rejected.idea_id}): {issues}")
        writer.record_raw(
            outcome, provider=images.name, model=images.model, quality=quality, cost_usd=cost
        )
        advance()

    worker = PageWorker(
        provider=images,
        book_dir=target,
        aspect=aspect,
        quality=quality,
        concurrency=workers,
        qa=checker,
        preview=preview,
        reserve=pool,
        max_retries=settings.qa_max_retries,
        max_ideas=settings.qa_max_ideas,
        over_budget=costs.over_budget,
        on_spent=spend,
    )
    with progress.track("Grafiki", len(jobs)) as advance:
        result = worker.run(jobs, on_done=lambda outcome: report(outcome, advance))
    warn(progress, replaced_scenes(jobs, result.outcomes, ideas))
    usage = result.usage
    fatal_error = result.fatal_error
    progress.info(
        f"Surowe grafiki: {len(result.ok)}/{len(jobs)} ok, tokeny: "
        f"{usage.input_tokens} wejście / {usage.output_tokens} wyjście, "
        f"koszt {format_usd(costs.by_kind.get('images', 0.0))}. Zapisano: {target / RAW_DIR}"
    )
    if checker is not None:
        qa_usage = result.qa_usage
        progress.info(
            f"QA: odrzucono {plural(result.rejected, 'grafikę', 'grafiki', 'grafik')} "
            f"(w {target / REJECTED_DIR}), "
            f"zapasowe pomysły: użyto {pool.used}/{pool.used + pool.remaining}, "
            f"tokeny: {qa_usage.input_tokens} wejście / {qa_usage.output_tokens} wyjście, "
            f"koszt {format_usd(costs.by_kind.get('qa', 0.0))}."
        )
    skipped = len(jobs) - len(result.outcomes)
    budget_error = None
    if result.budget_exceeded:
        budget_error = (
            f"przekroczony limit kosztu książki {format_usd(costs.limit_usd)} "
            f"({spent_text(costs)}), pominięto "
            f"{plural(skipped, 'stronę', 'strony', 'stron')}"
        )
    status = writer.update_status(fatal_error, budget_error=budget_error)
    progress.info(f"Manifest: {writer.path} (status: {status})")
    log_event(
        _log,
        logging.INFO,
        "images_done",
        ok=len(result.ok),
        failed=len(result.failed),
        rejected=result.rejected,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        qa_input_tokens=result.qa_usage.input_tokens,
        qa_output_tokens=result.qa_usage.output_tokens,
        status=status,
        fatal_error=fatal_error,
        budget_exceeded=budget_error is not None,
        skipped=skipped,
        cost_usd=costs.spent,
        book_cost_usd=manifest.cost_usd,
    )
    outcome = ImagesResult(
        status=status,
        planned=[job.name for job in jobs],
        ok=[o.name for o in result.ok],
        failed=[o.name for o in result.failed],
        rejected=result.rejected,
        cost_usd=costs.spent,
    )
    if fatal_error is not None:
        lines = [fatal_error, f"po usunięciu przyczyny: kdp-studio images {target}"]
        return _with_errors(outcome, lines, fatal=True)
    if budget_error is not None:
        lines = [
            budget_error,
            f"dokończ z wyższym limitem: kdp-studio images {target} --max-cost …",
        ]
        return _with_errors(outcome, lines, budget=True)
    regenerated = {o.name for o in result.ok}
    cover = manifest.cover
    if cover is not None:
        redone = sorted(regenerated & {cover.front_page, *cover.thumbnails})
        if redone:
            warn(
                progress,
                [
                    f"okładka używa stron wygenerowanych ponownie ({', '.join(redone)}); "
                    f"odśwież ją: kdp-studio cover {target}"
                ],
            )
    front = writer.front
    if front is not None and front.layout == "fallback" and front.fallback_source in regenerated:
        warn(
            progress,
            [
                f"{FRONT_NAME} używa grafiki {front.fallback_source} sprzed ponownego "
                f"generowania; odśwież ją: kdp-studio belongs-to {target}"
            ],
        )
    if result.failed:
        failed = ", ".join(o.name for o in result.failed)
        warn(progress, [f"nieudane strony: {failed}; ponów: kdp-studio images {target}"])
    return outcome


def _with_errors(
    result: ImagesResult, lines: list[str], *, fatal: bool = False, budget: bool = False
) -> ImagesResult:
    return replace(result, errors=lines, fatal=fatal, budget_exceeded=budget)
