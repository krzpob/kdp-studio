"""Usługa `aplus` (FR-24): grafiki i teksty modułów A+ Content, po okładce.

`aplus_plan()` mówi bez wywołań API i bez zmian w plikach, co krok zrobi i ile to kosztuje
(`--plan`, #90); UI pokazuje z niego koszt przed potwierdzeniem `--redo-feature` (FR-25, UI-4).
`read_aplus_texts()` i `save_aplus_texts()` to poprawki `aplus/texts.yaml` z UI (UI-7): ten sam
model co krok A+, który plik poprawiony ręcznie zostawia.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError

from kdp_studio.book_input import AplusBookInput, Resolved
from kdp_studio.config import AplusComparisonBook, AplusLayout, AppConfig
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.aplus import (
    APLUS_DIR,
    TEXTS_FILE,
    AplusError,
    AplusRun,
    aplus_blockers,
    dump_texts,
    load_other_book,
    load_texts,
    plan_aplus,
)
from kdp_studio.pipeline.aplus_backdrop import BackdropWork
from kdp_studio.pipeline.aplus_images import AplusImageError
from kdp_studio.pipeline.aplus_models import AplusCopy
from kdp_studio.pipeline.aplus_preview import PREVIEW_FILE
from kdp_studio.pipeline.aplus_text import (
    alt_issues,
    apply_limits,
    caption_issues,
    copy_issues,
)
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.manifest import Manifest, ManifestWriter, sha256_bytes
from kdp_studio.pipeline.output import write_bytes_atomic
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
from kdp_studio.services.fonts import glyph_problems
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    given_limit,
    image_providers,
    save_limit,
    text_provider,
)
from kdp_studio.services.published import warn_published

_log = logging.getLogger(__name__)

TEXT_NOTES = {
    "edited": "Teksty A+ poprawione ręcznie: zostają.",
    "current": "Teksty A+ aktualne: zostają.",
}


@dataclass(frozen=True, kw_only=True)
class AplusRequest(Request):
    """Z `values` liczą się sekcja `aplus` (`layout`, `color_page`, `feature_images`, `qa`,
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
    problems: list[str] = field(default_factory=list)  # banery, które nie powstały

    @property
    def complete(self) -> bool:
        return not self.budget_exceeded and self.provider_error is None and not self.problems


def aplus_layout(resolved: Resolved, manifest: Manifest) -> AplusLayout:
    """Układ A+: wybór z flagi albo pliku, potem dotychczasowy układ książki, na końcu
    ustawienia. Ponowienie bez wyboru nie może przebudować gotowego A+."""
    section = resolved.input.aplus or AplusBookInput()
    if manifest.aplus is not None and not resolved.given("aplus.layout"):
        return manifest.aplus.layout
    return section.layout or "classic"


def _banners_problems(config: AppConfig, run: AplusRun, market: str) -> list[str]:
    """Czcionka i zdanie na banerze, zanim krok zapłaci za tło (FR-19)."""
    path = config.for_market(market).settings.cover.title_font_path
    if not path.is_file():
        return [f"brak czcionki banerów A+ {path} (cover.title_font albo font rynku {market})"]
    return glyph_problems(config, market, "cover", run.sentence())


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
    return AplusBookInput(
        layout=info.layout, color_page=info.color_page is not None, comparison=books or None
    )


@dataclass
class _Prepared:
    writer: ManifestWriter
    run: AplusRun
    resolved: Resolved
    texts_state: str
    need_images: bool
    need_vision: bool
    backdrop: BackdropWork | None  # tło banerów do zrobienia albo sprawdzenia
    given: float | None  # limit podany w tym uruchomieniu (zostaje limitem książki)
    limit: float  # limit kosztu kroku (FR-10, #128)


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
    check_book_file(resolved, manifest, progress)
    blockers = aplus_blockers(request.book, manifest)
    if blockers:
        raise DataError(blockers)
    ideas = load_book_ideas(request.book)
    warn_published(progress, manifest, ideas.book)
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
    layout = aplus_layout(resolved, manifest)
    if layout == "banners" and (
        (resolved.given("aplus.feature_images") and section.feature_images)
        or (resolved.given("aplus.color_page") and not section.color_page)
    ):
        progress.info(
            "Układ banners nie ma kolumn: opcje grafik kolumn i pokolorowanej strony się nie "
            "liczą (baner „przed i po” zawsze pokazuje jedną stronę w kolorze)."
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
        layout,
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
    if run.in_banners and (problems := _banners_problems(config, run, manifest.input.market)):
        raise DataError(problems)
    try:
        texts_state = run.texts_state()
    except AplusError as e:
        raise DataError(e.errors) from e
    backdrop = run.backdrop().work() if run.in_banners else None
    need_images = run.color_needed() or run.features_needed() or backdrop is not None
    need_vision = run.features_need_vision() or (backdrop is not None and run.qa)
    given = given_limit(resolved, "aplus")
    limit = book_limit(config, manifest, given, "aplus")
    return _Prepared(
        writer, run, resolved, texts_state, need_images, need_vision, backdrop, given, limit
    )


def aplus_plan(config: AppConfig, request: AplusRequest, progress: Progress) -> StepPlan:
    """Plan A+ (#90): teksty, pokolorowana strona i grafiki kolumn tylko tam, gdzie ich
    brakuje albo są nieaktualne; grafiki modułów składa program bez wywołań API."""
    prepared = _prepare(config, request, progress)
    run = prepared.run
    models = config.settings.models
    text = models.text if prepared.texts_state == "new" else None
    image = models.image if prepared.need_images else None
    vision = models.vision if prepared.need_vision else None
    limit = cost_limit(config, prepared.limit, [m for m in (text, image, vision) if m])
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
        backdrop=prepared.backdrop,
        in_banners=run.in_banners,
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
    level = check_log_level(config, inp.log_level)
    if prepared.texts_state == "new":
        run.text_provider = text_provider(config, factory)
    if prepared.need_images:
        run.image_provider, run.vision = image_providers(
            config,
            run.manifest.input.format,
            inp.image_provider,
            prepared.need_vision,
            factory,
        )
    models = [p.model for p in (run.text_provider, run.image_provider, run.vision) if p]
    if models:
        run.costs = cost_tracker(config, prepared.limit, models, run.manifest.cost_usd)
    with book_session(request.book, level):
        save_limit(config, prepared.writer, prepared.given, progress, "aplus")
        with run_step(progress, StepTimer(), "aplus", run.costs):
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
        layout=info.layout,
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
    problems = [f"nie powstał {line}" for line in info.module_errors]
    warn(progress, problems)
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
        problems=problems,
    )


# --- Poprawki tekstów A+ (FR-25, UI-7) -----------------------------------------------------------


@dataclass(frozen=True)
class AplusTexts:
    """Teksty z `aplus/texts.yaml`. `copy` None: pliku nie ma albo jest zły (`errors`)."""

    copy: AplusCopy | None
    sha256: str | None  # bajtów, które przeczytano; None: brak pliku
    edited: bool  # plik różni się od zapisanego przez program: krok A+ go zostawi
    errors: list[str] = field(default_factory=list)


def read_aplus_texts(target: Path, manifest: Manifest) -> AplusTexts:
    """Teksty A+ do poprawek, bez blokady i bez zapisu."""
    path = target / APLUS_DIR / TEXTS_FILE
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return AplusTexts(None, None, False)
    except OSError as e:
        return AplusTexts(None, None, False, [f"{path}: {e.strerror}"])
    sha = sha256_bytes(data)
    info = manifest.aplus
    edited = info is not None and info.texts_sha256 is not None and sha != info.texts_sha256
    try:
        copy = load_texts(path)
    except AplusError as e:
        return AplusTexts(None, sha, edited, e.errors)
    return AplusTexts(copy, sha, edited)


@dataclass(frozen=True, kw_only=True)
class SaveAplusTextsRequest(Request):
    """Cała treść `aplus/texts.yaml` po poprawce (model `AplusCopy` jako dane).
    `expected_sha256`: suma pliku, który poprawiano; inny plik na dysku to odmowa."""

    book: Path
    texts: dict[str, Any]
    expected_sha256: str | None = None


@dataclass(frozen=True)
class SaveAplusTextsResult:
    path: str
    sha256: str
    warnings: list[str]

    @property
    def complete(self) -> bool:
        return True


def save_aplus_texts(
    config: AppConfig, request: SaveAplusTextsRequest, progress: Progress
) -> SaveAplusTextsResult:
    """Zapisuje poprawione teksty A+ pod blokadą książki, bez wywołań API. Kolejny krok A+
    zostawia je (plik inny niż zapisany przez program) i składa z nimi podgląd i manifest."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    target = request.book
    with book_session(target, level):
        manifest = open_book(target).manifest
        path = target / APLUS_DIR / TEXTS_FILE
        if manifest.aplus is None or not path.is_file():
            raise DataError(
                [f"książka nie ma jeszcze tekstów A+: najpierw kdp-studio aplus {target}"]
            )
        if request.expected_sha256 is not None and (
            sha256_bytes(path.read_bytes()) != request.expected_sha256
        ):
            raise DataError(
                [
                    f"{APLUS_DIR}/{TEXTS_FILE} zmienił się od otwarcia strony (krok A+ albo "
                    "edycja w innym programie). Odśwież stronę i popraw teksty jeszcze raz."
                ]
            )
        try:
            copy = AplusCopy.model_validate(request.texts)
        except ValidationError as e:
            raise DataError(
                [
                    f"{TEXTS_FILE}: {'.'.join(map(str, err['loc'])) or 'teksty'}: {err['msg']}"
                    for err in e.errors()
                ]
            ) from e
        data = dump_texts(copy)
        write_bytes_atomic(path, data)
        log_event(_log, logging.INFO, "aplus_texts_edited")
        progress.info(
            f"Zapisano: {path}. Krok A+ zostawi te teksty i złoży z nimi podgląd "
            f"(kdp-studio aplus {target}, bez nowych tekstów od modelu)."
        )
        market = config.markets.markets[manifest.input.market]
        texts = config.markets.aplus_for(market.locale)
        _, limits = apply_limits(
            copy, config.settings.aplus.limits, config.settings.aplus.banners.limits
        )
        keys = list(manifest.aplus.texts.alt) or list(copy.alt)
        warnings = [f"za długi tekst, kolejny krok A+ go skróci: {line}" for line in limits]
        banned = texts.banned if texts else None
        warnings += [f"teksty A+: {issue}" for issue in copy_issues(copy, banned)]
        warnings += [f"teksty A+: {issue}" for issue in alt_issues(copy, keys)]
        warnings += [f"teksty A+: {issue}" for issue in caption_issues(copy)]
        warn(progress, warnings)
    return SaveAplusTextsResult(str(path), sha256_bytes(data), warnings)
