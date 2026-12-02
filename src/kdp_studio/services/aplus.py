"""Usługa `aplus` (FR-24): grafiki i teksty modułów A+ Content, po okładce.

`aplus_plan()` mówi bez wywołań API i bez zmian w plikach, co krok zrobi i ile to kosztuje
(`--plan`, #90); UI pokazuje z niego koszt przed potwierdzeniem `--redo-feature` (FR-25, UI-4).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from kdp_studio.book_input import AplusBookInput, Resolved
from kdp_studio.config import AplusComparisonBook, AppConfig
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.aplus import (
    APLUS_DIR,
    TEXTS_FILE,
    AplusError,
    AplusRun,
    aplus_blockers,
    load_other_book,
    plan_aplus,
)
from kdp_studio.pipeline.aplus_images import AplusImageError
from kdp_studio.pipeline.aplus_preview import PREVIEW_FILE
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.manifest import Manifest, ManifestWriter
from kdp_studio.pipeline.plan import Estimator, StepPlan, aplus_items
from kdp_studio.providers.base import ProviderError
from kdp_studio.services.common import (
    Request,
    book_session,
    check_book_file,
    check_log_level,
    image_quality,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.errors import DataError, ProviderFailedError
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    cost_limit,
    cost_tracker,
    image_providers,
    text_provider,
)

_log = logging.getLogger(__name__)

TEXT_NOTES = {
    "edited": "Teksty A+ poprawione ręcznie: zostają.",
    "current": "Teksty A+ aktualne: zostają.",
}


@dataclass(frozen=True, kw_only=True)
class AplusRequest(Request):
    """Z `values` liczą się sekcja `aplus` (`color_page`, `feature_images`, `qa`,
    `image_quality`, `max_cost`, `comparison`), `image_provider` i `log_level`.
    `redo_features`: kolumny z nową grafiką z modelu (`--redo-feature`, numery od 1)."""

    book: Path
    redo_features: list[int] = field(default_factory=list)


@dataclass(frozen=True)
class AplusResult:
    status: Literal["ok", "partial", "failed"]
    files: int  # grafiki modułów
    written_images: bool
    texts_source: str
    cost_usd: float  # koszt tego uruchomienia
    budget_exceeded: bool = False  # limit kosztu: brakujące grafiki kolumn to strony książki
    provider_error: str | None = None  # niekrytyczny błąd dostawcy (grafika z kolumny strony)

    @property
    def complete(self) -> bool:
        return not self.budget_exceeded and self.provider_error is None


def use_feature_images(resolved: Resolved, made: bool, redo: list[int]) -> bool:
    """Czy kolumny mają grafiki z modelu. Z `redo` wystarczy, że książka już je ma (`made`;
    wybór z flagi albo pliku ma pierwszeństwo): samo `--redo-feature` nie zamienia kolumn
    ze stronami książki na płatne grafiki."""
    if redo and made and not resolved.given("aplus.feature_images"):
        return True
    section = resolved.input.aplus
    return section is not None and bool(section.feature_images)


def previous_options(manifest: Manifest) -> AplusBookInput:
    """Opcje A+, od których zależą moduły i strony kolumn, odtworzone z manifestu: kolorowana
    strona i tabela porównawcza. UI podaje je przy nowych grafikach kolumn, żeby ponowienie
    nie zmieniło reszty A+ (w CLI te same opcje trzeba podać jak poprzednio)."""
    info = manifest.aplus
    if info is None:
        return AplusBookInput()
    books = [
        AplusComparisonBook(asin=column.asin, book=column.book)
        for column in info.chart
        if column.asin is not None
    ]
    return AplusBookInput(color_page=info.color_page is not None, comparison=books or None)


@dataclass
class _Prepared:
    writer: ManifestWriter
    run: AplusRun
    resolved: Resolved
    texts_state: str
    need_images: bool


def _prepare(config: AppConfig, request: AplusRequest, progress: Progress) -> _Prepared:
    """Kontrole bez wywołań API, wspólne dla kroku i planu."""
    resolved = request.resolve(config)
    if resolved.file is not None:
        progress.info(f"Plik parametrów książki: {resolved.file.path}")
    inp = resolved.input
    section = inp.aplus or AplusBookInput()
    check_log_level(config, inp.log_level)
    quality = image_quality(config, section.image_quality)
    writer = open_book(request.book)
    manifest = writer.manifest
    check_book_file(resolved, manifest)
    blockers = aplus_blockers(request.book, manifest)
    if blockers:
        raise DataError(blockers)
    ideas = load_book_ideas(request.book)
    market = config.markets.markets[manifest.input.market]
    aplus_texts = config.markets.aplus_for(market.locale)
    if aplus_texts is None:
        warn(
            progress,
            [
                f"brak list zakazanych sformułowań A+ dla {market.locale} (aplus_texts w "
                "markets.yaml): teksty bez kontroli w kodzie"
            ],
        )
    plan = plan_aplus(
        request.book,
        manifest,
        ideas.book.title,
        config,
        market,
        aplus_texts.chart if aplus_texts else None,
        section.comparison or [],
        load_other_book,
    )
    made = manifest.aplus is not None and bool(manifest.aplus.feature_images)
    run = AplusRun(
        book_dir=request.book,
        manifest=manifest,
        ideas=ideas,
        config=config,
        market=market,
        banned=aplus_texts.banned if aplus_texts else None,
        plan=plan,
        color_page=bool(section.color_page),
        quality=quality,
        feature_images=use_feature_images(resolved, made, request.redo_features),
        qa=section.qa if section.qa is not None else config.settings.aplus.features.qa,
        redo_features=request.redo_features,
        log=progress.info,
    )
    problems = run.redo_problems()
    if problems:
        raise DataError([f"--redo-feature: {problem}" for problem in problems])
    try:
        texts_state = run.texts_state()
    except AplusError as e:
        raise DataError(e.errors) from e
    need_images = run.color_needed() or run.features_needed()
    return _Prepared(writer, run, resolved, texts_state, need_images)


def aplus_plan(config: AppConfig, request: AplusRequest, progress: Progress) -> StepPlan:
    """Plan A+ (#90): teksty, pokolorowana strona i grafiki kolumn tylko tam, gdzie ich
    brakuje albo są nieaktualne; grafiki modułów składa program bez wywołań API."""
    prepared = _prepare(config, request, progress)
    run = prepared.run
    section = prepared.resolved.input.aplus or AplusBookInput()
    models = config.settings.models
    text = models.text if prepared.texts_state == "new" else None
    image = models.image if prepared.need_images else None
    vision = models.vision if prepared.need_images and run.features_need_vision() else None
    limit = cost_limit(config, section.max_cost, [m for m in (text, image, vision) if m])
    settings = config.settings
    items = aplus_items(
        Estimator(settings.api_pricing, settings.cost_estimate),
        text=text,
        image=image,
        vision=vision,
        quality=run.quality,
        color_page=run.color_page_name(),
        features=run.feature_work(),
        feature_tries=run.feature_tries(),
    )
    notes = list(run.plan.warnings) + run.theme_warnings()
    if prepared.texts_state in TEXT_NOTES:
        notes.append(TEXT_NOTES[prepared.texts_state])
    extra = run.extra_features() if run.redo_features else []
    if extra:
        notes.append(f"Nowe grafiki dostaną też kolumny {', '.join(map(str, extra))}.")
    notes.append(f"Grafiki modułów ({', '.join(run.plan.modules)}) składa program bez API.")
    return StepPlan(
        step="aplus",
        book=str(request.book),
        items=items,
        notes=notes,
        book_cost_usd=run.manifest.cost_usd,
        limit_usd=limit,
    )


def aplus_book(
    config: AppConfig,
    request: AplusRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> AplusResult:
    """Krok A+ pod blokadą książki: grafiki, teksty, podgląd, wpis w manifeście."""
    prepared = _prepare(config, request, progress)
    run = prepared.run
    inp = prepared.resolved.input
    section = inp.aplus or AplusBookInput()
    level = check_log_level(config, inp.log_level)
    if prepared.texts_state == "new":
        run.text_provider = text_provider(config, factory)
    if prepared.need_images:
        run.image_provider, run.vision = image_providers(
            config,
            run.manifest.input.format,
            inp.image_provider,
            run.features_need_vision(),
            factory,
        )
    models = [p.model for p in (run.text_provider, run.image_provider, run.vision) if p]
    if models:
        run.costs = cost_tracker(config, section.max_cost, models, run.manifest.cost_usd)
    with book_session(request.book, level), run_step(progress, StepTimer(), "aplus", run.costs):
        return _make_aplus(prepared.writer, run, progress)


def _redo_features(writer: ManifestWriter, run: AplusRun, progress: Progress) -> None:
    """Odkłada stare grafiki kolumn z `--redo-feature`, zanim powstanie pierwsza nowa."""
    extra = run.extra_features()
    if extra:
        warn(
            progress,
            [
                f"nowe grafiki dostaną też kolumny {', '.join(map(str, extra))}: nie mają "
                "grafiki albo zmieniła się ich strona, motyw lub model (sprawdź, czy opcje są "
                "takie jak poprzednio)"
            ],
        )
    moved = run.set_aside_features()
    writer.save()
    log_event(_log, logging.INFO, "aplus_redo", columns=list(run.redo_features), extra=extra)
    for path in moved:
        progress.info(f"Poprzednia grafika: {path}")


def _make_aplus(writer: ManifestWriter, run: AplusRun, progress: Progress) -> AplusResult:
    target = run.book_dir
    warn(progress, run.plan.warnings)
    if run.redo_features:
        _redo_features(writer, run, progress)
    try:
        outcome = run.run()
    except AplusError as e:
        raise DataError(e.errors) from e
    except AplusImageError as e:
        raise DataError([f"A+: {e}"]) from e
    except ProviderError as e:  # błąd krytyczny dostawcy: tylko koszt do manifestu
        if run.costs is not None and run.costs.spent > 0:
            writer.manifest.cost_usd = round(writer.manifest.cost_usd + run.costs.spent, 6)
            writer.save()
        lines = [f"A+: {e}"]
        if run.redo_features:  # stare grafiki są już w aplus/rejected/
            lines.append(
                f"po usunięciu przyczyny: kdp-studio aplus {target} --feature-images "
                "(z tymi samymi opcjami) zrobi tylko brakujące grafiki"
            )
        raise ProviderFailedError(lines) from e
    info = outcome.info
    spent = run.costs.spent if run.costs is not None else 0.0
    writer.manifest.aplus = info
    writer.manifest.cost_usd = round(writer.manifest.cost_usd + spent, 6)
    writer.save()
    log_event(
        _log,
        logging.INFO,
        "aplus_done",
        modules=[m.name for m in info.modules],
        images_written=outcome.written_images,
        texts=outcome.texts_source,
        background=info.background.name if info.background else None,
        cost_usd=round(spent, 6),
        status=info.status,
    )
    files = sum(len(m.files) for m in info.modules)
    state = "zapisane" if outcome.written_images else "aktualne, bez zmian"
    progress.info(f"Grafiki A+: {files} w {target / APLUS_DIR} ({state}).")
    if info.background is not None:
        bg = info.background
        darker = f", przyciemnione {bg.darkened_steps}×" if bg.darkened_steps else ""
        progress.info(f"Tło mockupów: {bg.name} (ΔE {bg.delta_e:g}{darker}).")
    progress.info(f"Teksty A+: {outcome.texts_source} ({target / APLUS_DIR / TEXTS_FILE}).")
    for module in info.modules:
        if module.skipped:
            progress.info(f"{module.name}: pominięty ({module.skipped}).")
    warn(progress, info.warnings[len(run.plan.warnings) :])
    if run.costs is not None:
        progress.info(
            f"Koszt A+: {format_usd(spent)}; książka: {format_usd(run.costs.total)} z limitu "
            f"{format_usd(run.costs.limit_usd)}."
        )
    progress.info(f"Podgląd z przyciskami kopiowania: {target / PREVIEW_FILE}")
    error = outcome.provider_error
    return AplusResult(
        status=info.status,
        files=files,
        written_images=outcome.written_images,
        texts_source=outcome.texts_source,
        cost_usd=spent,
        budget_exceeded=outcome.budget_exceeded,
        provider_error=None if error is None else str(error),
    )
