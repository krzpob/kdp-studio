"""Usługa `market-copy` (FR-29): kopia gotowej książki na rynek o innym języku.

Jedno wywołanie modelu tekstowego pisze tytuł, podtytuł i słowa kluczowe od nowa, a opis KDP
i teksty A+ tłumaczy. Reszta nie kosztuje: strony są kopiowane, a strony wstępne, okładkę
i grafiki A+ program składa od nowa z zapisanych grafik, z tekstami i czcionką rynku.
Oryginał jest tylko czytany. Kopia to osobna książka z własnym manifestem (sekcja `source`
mówi, skąd powstała), bez wpisu `published` oryginału (FR-28).
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from pathlib import Path

from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, BookMetadata, BookSpec, ThemeCheck
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline import cmyk
from kdp_studio.pipeline.aplus import (
    APLUS_DIR,
    TEXTS_FILE,
    AplusError,
    AplusRun,
    aplus_blockers,
    copied_plan,
    dump_texts,
)
from kdp_studio.pipeline.aplus import RAW_DIR as APLUS_RAW_DIR
from kdp_studio.pipeline.aplus_images import AplusImageError
from kdp_studio.pipeline.aplus_models import AplusCopy, AplusInfo
from kdp_studio.pipeline.book import (
    LOCK_FILE,
    in_page_order,
    plan_finalize,
    postprocess_sha256,
    spec_from_manifest,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.ideas import DEFAULT_MAX_ATTEMPTS
from kdp_studio.pipeline.manifest import (
    CoverInfo,
    FrontKind,
    FrontMatter,
    FrontPage,
    Manifest,
    ManifestIdeas,
    ManifestInput,
    ManifestPage,
    ManifestWriter,
    PageFilesInfo,
    ProviderInfo,
    SourceInfo,
    sha256_bytes,
    sha256_text,
)
from kdp_studio.pipeline.market_copy import MarketCopyTexts, MarketCopyWriter, aplus_fields
from kdp_studio.pipeline.output import (
    IDEAS_FILE,
    PROMPTS_FILE,
    RAW_DIR,
    SVG_DIR,
    book_dir,
    write_bytes_atomic,
    write_json_atomic,
)
from kdp_studio.pipeline.plan import Estimator, PlanItem, StepPlan
from kdp_studio.pipeline.protected import spec_decision
from kdp_studio.providers.base import ProviderError, TextProvider, Usage
from kdp_studio.services.aplus import read_aplus_texts
from kdp_studio.services.common import (
    Request,
    book_layout,
    book_session,
    check_log_level,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.cover import (
    COVER_DIR,
    Converter,
    CoverSetup,
    cover_geometry,
    make_saved_cover,
    saved_cover_problem,
    saved_cover_setup,
)
from kdp_studio.services.errors import AppError, BookBusyError, DataError, ProviderFailedError
from kdp_studio.services.finalize import finalize_step
from kdp_studio.services.fonts import glyph_problems
from kdp_studio.services.front_matter import front_prompt
from kdp_studio.services.front_pages import FRONT_KINDS, finalize_front, load_texts
from kdp_studio.services.ideas import warn_keyword_support
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    cost_limit,
    cost_tracker,
    text_provider,
)
from kdp_studio.validation import plural

_log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class MarketCopyRequest(Request):
    """Z `values` liczą się `output_dir` (domyślnie katalog, w którym leży oryginał),
    `max_cost` (limit kopii) i `log_level`."""

    book: Path  # oryginał
    market: str  # rynek docelowy


@dataclass(frozen=True)
class MarketCopyResult:
    book: Path  # katalog kopii
    market: str
    title: str
    cost_usd: float
    cover: bool  # kopia ma okładkę
    aplus: bool  # kopia ma A+
    problems: list[str] = field(default_factory=list)  # czego nie udało się złożyć

    @property
    def complete(self) -> bool:
        return not self.problems


# --- Kontrole bez wywołań API --------------------------------------------------------------------


def language_code(config: AppConfig, market: str) -> str:
    """Język rynku bez odmiany: `en` dla US, UK, CA i AU."""
    return config.markets.markets[market].locale.split("-")[0]


def market_problems(config: AppConfig, manifest: Manifest, market: str) -> list[str]:
    """Dlaczego książka nie może mieć kopii na ten rynek (język, czcionka, tłumaczenia, FR-21)."""
    markets = config.markets.markets
    own = manifest.input.market
    if market not in markets:
        return [f"--market: nieznany rynek '{market}'. Dostępne: {', '.join(markets)}"]
    if own not in markets:
        return [f"rynku książki {own} nie ma w markets.yaml"]
    if language_code(config, market) == language_code(config, own):
        return [
            f"--market: książka na rynek {own} ma już język rynku {market} "
            f"({markets[market].language}): KDP sprzedaje ją także tam, a druga książka "
            "z inną pisownią byłaby duplikatem. Kopia powstaje tylko na rynek o innym języku"
        ]
    problems = [
        p for which in ("cover", "belongs_to") for p in glyph_problems(config, market, which)
    ]
    if manifest.input.copyright_owner is not None:
        try:
            load_texts(config, market)
        except DataError as e:
            problems += e.errors
    source_spec = spec_from_manifest(manifest)
    if spec_decision(source_spec, config).mode == "public_domain":
        decision = spec_decision(source_spec.model_copy(update={"market": market}), config)
        if decision.mode != "public_domain":
            problems.append(
                f"temat korzysta z wyjątku domeny publicznej, który nie obejmuje rynku {market}: "
                "strony pokazują postać, której tam nie wolno użyć (protected_names.yaml)"
            )
    return list(dict.fromkeys(problems))


def copy_markets(config: AppConfig, manifest: Manifest) -> list[str]:
    """Rynki, na które ta książka może mieć kopię, w kolejności `markets.yaml` (wybór w UI)."""
    return [m for m in config.markets.markets if not market_problems(config, manifest, m)]


@dataclass
class _Copy:
    """Sprawdzone żądanie: oryginał, kopia i to, co da się przenieść bez modelu."""

    config: AppConfig  # dla rynku kopii (czcionki i napisy, FR-19)
    source: Path
    target: Path
    market: str
    manifest: Manifest  # oryginału, tylko do odczytu
    ideas: BookIdeas  # oryginału
    spec: BookSpec  # kopii
    given: float | None
    limit: float
    cover: CoverInfo | None  # okładka do złożenia z zapisanych grafik
    cover_setup: CoverSetup | None
    aplus: AplusCopy | None  # teksty A+ do tłumaczenia
    notes: list[str]  # co wypadnie z kopii i dlaczego


def _target(config: AppConfig, request: MarketCopyRequest, spec: BookSpec) -> Path:
    resolved = request.resolve(config)
    source = request.book
    parent = source.parent if source.name not in ("", "..") else source.resolve().parent
    if resolved.given("output_dir") and resolved.input.output_dir is not None:
        parent = Path(resolved.input.output_dir)
    target = book_dir(parent, spec)
    if target.exists():
        raise DataError(
            [
                f"{target} już istnieje. Usuń ten katalog albo wybierz inny --output-dir; "
                "program nie nadpisuje książki"
            ]
        )
    return target


def check_market_copy(
    config: AppConfig, request: MarketCopyRequest, converter: Converter = cmyk.converter_from
) -> _Copy:
    """Wszystkie kontrole przed wywołaniem modelu, wspólne dla kroku i planu; bez zapisu."""
    source = request.book
    resolved = request.resolve(config)
    manifest = open_book(source).manifest
    if (source / LOCK_FILE).exists():
        raise BookBusyError(
            [
                f"na oryginale {source} pracuje inne uruchomienie kdp-studio (plik {LOCK_FILE}). "
                "Poczekaj na koniec kroku; jeśli żaden nie działa, usuń ten plik"
            ]
        )
    if problems := market_problems(config, manifest, request.market):
        raise DataError(problems)
    missing = [
        p.name
        for p in manifest.pages
        if p.status != "ok" or not (source / f"{p.name}.png").is_file()
    ]
    if missing:
        raise DataError(
            [
                f"oryginał nie jest gotowy, strony bez statusu ok: {', '.join(missing)}; "
                f"najpierw kdp-studio images i finalize {source}"
            ]
        )
    ideas = load_book_ideas(source)
    spec = spec_from_manifest(manifest).model_copy(update={"market": request.market})
    target = _target(config, request, spec)
    market_config = config.for_market(request.market)
    notes: list[str] = []

    cover, setup = manifest.cover, None
    if cover is not None:
        problem = saved_cover_problem(source, manifest, cover_geometry(market_config, manifest))
        if problem is None:
            setup = saved_cover_setup(market_config, cover, converter)
            language = config.markets.markets[manifest.input.market].language
            if setup.tagline and market_config.markets.markets[request.market].language != language:
                notes.append(
                    f"kopia bez hasła „{setup.tagline}” (nie jest tłumaczone); dodasz je: "
                    f"kdp-studio cover {target} --tagline …"
                )
                setup = replace(setup, tagline=None)
        else:
            notes.append(f"kopia bez okładki: {problem}; zrobi ją kdp-studio cover {target}")
            cover = None
    aplus = None
    if manifest.aplus is not None:
        if cover is None or cover.status != "ok" or aplus_blockers(source, manifest):
            notes.append("kopia bez A+: oryginał nie ma gotowej okładki, z której powstają grafiki")
        else:
            texts = read_aplus_texts(source, manifest)
            aplus = texts.copy if texts.copy is not None else manifest.aplus.texts
            if not aplus_fields(aplus):
                notes.append(
                    f"kopia bez A+: oryginał nie ma tekstów A+; zrobi je kdp-studio aplus {target}"
                )
                aplus = None
    _, geometry = book_layout(market_config, spec)
    params = market_config.ages[spec.age].postprocess.model_dump_json()
    stale = plan_finalize(source, manifest, postprocess_sha256(params, geometry))
    if stale:
        notes.append(
            f"ustawienia obróbki albo surowe grafiki zmieniły się od złożenia oryginału: "
            f"{plural(len(stale), 'strona', 'strony', 'stron')} kopii powstanie od nowa "
            "z surowych grafik i może się różnić od oryginału"
        )
    given = resolved.input.max_cost if resolved.given("max_cost") else None
    limit = cost_limit(config, given, [config.settings.models.text])
    return _Copy(
        config=market_config,
        source=source,
        target=target,
        market=request.market,
        manifest=manifest,
        ideas=ideas,
        spec=spec,
        given=given,
        limit=limit,
        cover=cover,
        cover_setup=setup,
        aplus=aplus,
        notes=notes,
    )


def market_copy_plan(
    config: AppConfig,
    request: MarketCopyRequest,
    progress: Progress,
    converter: Converter = cmyk.converter_from,
) -> StepPlan:
    """Plan kopii (#90): jedno wywołanie modelu tekstowego, bez wywołań API i bez zapisu."""
    copy = check_market_copy(config, request, converter)
    settings = config.settings
    call = Estimator(settings.api_pricing, settings.cost_estimate).call(
        "text", settings.models.text, 1, DEFAULT_MAX_ATTEMPTS
    )
    profile = config.markets.markets[copy.market]
    reason = "tytuł, podtytuł i słowa kluczowe od nowa, opis KDP przetłumaczony"
    if copy.aplus is not None:
        reason = "tytuł, podtytuł i słowa kluczowe od nowa, opis KDP i teksty A+ przetłumaczone"
    reused = ["strony do kolorowania", "strony wstępne"]
    if copy.cover is not None:
        reused.append("okładka")
    if copy.aplus is not None:
        reused.append("grafiki A+")
    return StepPlan(
        step="market-copy",
        book=str(copy.target),
        items=[PlanItem(name=f"teksty na rynek {copy.market}", reason=reason, calls=[call])],
        notes=[
            f"Kopia książki {copy.source} na rynek {copy.market} ({profile.name}): {copy.target}.",
            f"Bez wywołań API, z grafik oryginału: {', '.join(reused)}.",
            *(f"{note[0].upper()}{note[1:]}." for note in copy.notes),
        ],
        book_cost_usd=0.0,
        limit_usd=copy.limit,
    )


# --- Manifest kopii ------------------------------------------------------------------------------


def _copy_input(copy: _Copy) -> ManifestInput:
    """Parametry oryginału z rynkiem, limitem i katalogiem kopii. Plik parametrów i nadpisania
    dotyczyły oryginału, a tabela porównawcza książek z jego rynku."""
    data = copy.manifest.input.model_copy(deep=True)
    data.market = copy.market
    data.max_cost = copy.limit
    data.output_dir = str(copy.target.parent.resolve())
    data.config_file, data.overrides = None, []
    data.section_limits = True
    for section in (data.front_matter, data.belongs_to, data.cover, data.aplus):
        if section is not None:
            section.max_cost = None
    if data.aplus is not None:
        data.aplus.comparison = None
    return data


def _copy_page(page: ManifestPage) -> ManifestPage:
    """Gotowa strona bez historii kosztów i prób oryginału (koszt kopii zaczyna się od zera)."""
    return page.model_copy(
        deep=True,
        update={
            "action": None,
            "cost_usd": None,
            "usage": None,
            "qa_usage": None,
            "duration_s": None,
            "error": None,
            "rejected": [],
        },
    )


def _copy_front(copy: _Copy, ideas: BookIdeas, kind: FrontKind) -> FrontPage | None:
    """Strona wstępna z tą samą grafiką, do ponownego wpisania tekstów; None, gdy oryginał jej
    nie ma albo nie ma jej grafiki (krok 3 zrobi wtedy wersję bez modelu)."""
    front: FrontPage | None = getattr(copy.manifest.front_matter, kind)
    if front is None or front.layout is None:
        return None
    raw = copy.source / RAW_DIR / f"{FRONT_KINDS[kind].name}.png"
    text_only = front.layout == "text_only"
    if not text_only and (front.raw_sha256 is None or not raw.is_file()):
        return None
    result = front.model_copy(
        deep=True,
        update={
            "status": "pending" if text_only else "raw_ok",
            "action": None,
            "final": None,
            "cost_usd": None,
            "usage": None,
            "qa_usage": None,
            "duration_s": None,
            "error": None,
            "rejected": [],
            "files": PageFilesInfo(raw=None if text_only else f"{RAW_DIR}/{raw.name}"),
        },
    )
    # Prompt grafiki zawiera tytuł książki. Aktualna grafika oryginału ma być aktualna także
    # w kopii, inaczej `front-matter` narysowałby ją od nowa tylko przez nowy tytuł.
    source_spec = spec_from_manifest(copy.manifest)
    before, _ = front_prompt(copy.config, source_spec, copy.ideas, kind)
    if front.prompt_sha256 == sha256_text(before):
        after, _ = front_prompt(copy.config, copy.spec, ideas, kind)
        result.prompt_sha256 = sha256_text(after)
    return result


def _theme_check(copy: _Copy) -> ThemeCheck | None:
    check = copy.ideas.theme_check
    return None if check is None else check.model_copy(update={"market": copy.market})


def _copy_manifest(
    copy: _Copy, ideas: BookIdeas, provider: TextProvider, usage: Usage, cost: float
) -> Manifest:
    """Manifest nowej książki. Wnętrze, opis, cenę, okładkę i A+ wpisują kolejne etapy, a wpis
    `published` zostaje tylko w oryginale (FR-28): kopia ma własny ASIN."""
    original = copy.manifest
    layout, _ = book_layout(copy.config, copy.spec)
    return Manifest(
        input=_copy_input(copy),
        providers=original.providers.model_copy(
            deep=True, update={"text": ProviderInfo(provider=provider.name, model=provider.model)}
        ),
        layout=layout,
        ideas=ManifestIdeas(
            count=original.ideas.count,
            reserve=original.ideas.reserve,
            reviewed=original.ideas.reviewed,
            usage=usage,
            cost_usd=cost,
            protected_terms=list(original.ideas.protected_terms),
        ),
        pages=[_copy_page(page) for page in original.pages],
        front_matter=FrontMatter(
            belongs_to=_copy_front(copy, ideas, "belongs_to"),
            title=_copy_front(copy, ideas, "title"),
            instructions=_copy_front(copy, ideas, "instructions"),
        ),
        cost_usd=cost,
        source=SourceInfo(book=str(copy.source.resolve()), market=original.input.market),
    )


# --- Pliki ---------------------------------------------------------------------------------------


def _copy_files(files: Iterable[Path], folder: Path) -> None:
    for path in files:
        if path.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, folder / path.name)


def _copy_book_files(copy: _Copy) -> None:
    """Surowe grafiki, gotowe strony i wektory, bez zmian w bajtach. Strony wstępne (PNG
    i wektory) program zrobi od nowa, bo mają teksty w języku oryginału."""
    names = [page.name for page in copy.manifest.pages]
    front = [info.name for info in FRONT_KINDS.values()]
    source, target = copy.source, copy.target
    _copy_files((source / RAW_DIR / f"{n}.png" for n in [*names, *front]), target / RAW_DIR)
    _copy_files((source / SVG_DIR / f"{n}.svg" for n in names), target / SVG_DIR)
    _copy_files((source / f"{n}.png" for n in names), target)
    _copy_files([source / PROMPTS_FILE], target)


# --- A+ ------------------------------------------------------------------------------------------


def _aplus_run(
    copy: _Copy, manifest: Manifest, ideas: BookIdeas, root: Path, progress: Progress
) -> AplusRun:
    """A+ kopii z modułami i stronami oryginału, bez modeli. `root`: katalog, w którym są
    zapisane grafiki z modelu (przed skopiowaniem plików to katalog oryginału)."""
    info = copy.manifest.aplus
    assert info is not None
    market = copy.config.markets.markets[copy.market]
    texts = copy.config.markets.aplus_for(market.locale)
    color = info.color_page
    return AplusRun(
        book_dir=root,
        manifest=manifest,
        ideas=ideas,
        config=copy.config,
        market=market,
        banned=None if texts is None else texts.banned,
        plan=copied_plan(info, manifest.pages, copy.config),
        color_page=color is not None and (copy.source / color.raw).is_file(),
        quality=copy.config.settings.image_quality,
        feature_images=bool(info.feature_images),
        log=progress.info,
        saved_only=True,
    )


def _seed_aplus(manifest: Manifest, info: AplusInfo) -> None:
    """Wpis A+ z samymi grafikami z modelu: reszta powstanie od nowa."""
    manifest.aplus = AplusInfo(
        layout=info.layout,
        created_at=info.created_at,
        modules=[],
        color_page=info.color_page,
        feature_images=info.feature_images,
        banners=info.banners,
    )


def _make_aplus(
    copy: _Copy, writer: ManifestWriter, ideas: BookIdeas, texts: AplusCopy, progress: Progress
) -> list[str]:
    """A+ kopii z zapisanych grafik; zwraca moduły, które nie powstały."""
    original = copy.manifest.aplus
    assert original is not None
    raws = [f.raw for f in original.feature_images]
    if original.color_page is not None:
        raws.append(original.color_page.raw)
    if (banners := original.banners) is not None:
        raws += [e.raw for e in (banners.backdrop, banners.color_page) if e is not None]
    out = copy.target / APLUS_DIR
    _copy_files((copy.source / raw for raw in raws), out / APLUS_RAW_DIR)
    _seed_aplus(writer.manifest, original)
    run = _aplus_run(copy, writer.manifest, ideas, copy.target, progress)
    data = dump_texts(texts)
    write_bytes_atomic(out / TEXTS_FILE, data)
    info = writer.manifest.aplus
    assert info is not None
    if info.banners is not None and info.banners.backdrop is not None:
        adopted = run.backdrop().adopted(info.banners.backdrop)
        info.banners = info.banners.model_copy(update={"backdrop": adopted})
    info.texts, info.texts_sha256 = texts, sha256_bytes(data)
    info.texts_inputs_sha256 = run.texts_inputs()
    outcome = run.run()
    writer.manifest.aplus = outcome.info
    writer.save()
    warn(progress, outcome.info.warnings)
    files = sum(len(module.files) for module in outcome.info.modules)
    progress.info(f"A+: {files} grafik i aplus.html w {copy.target} (teksty przetłumaczone).")
    return [f"A+: {line}" for line in outcome.info.module_errors]


# --- Krok ----------------------------------------------------------------------------------------


def _facts(copy: _Copy, provider: TextProvider, progress: Progress) -> tuple[list[str], str]:
    """Fakty nakładki A+ (zależą od parametrów książki i kolumn z modelu) i zdanie na banerze
    okładki, w języku rynku."""
    if copy.aplus is None or copy.manifest.aplus is None:
        return [], ""
    manifest = _copy_manifest(copy, copy.ideas, provider, Usage(), 0.0)
    _seed_aplus(manifest, copy.manifest.aplus)
    run = _aplus_run(copy, manifest, copy.ideas, copy.source, progress)
    return run.facts(), run.sentence()


def _write_texts(
    copy: _Copy, provider: TextProvider, costs: CostTracker, progress: Progress
) -> tuple[MarketCopyTexts, float]:
    progress.info(
        f"Piszę teksty na rynek {copy.market} ({provider.name}, {provider.model}): tytuł, "
        "podtytuł i słowa kluczowe od nowa, opis"
        + (" i teksty A+ przetłumaczone…" if copy.aplus is not None else " przetłumaczony…")
    )
    back_text = copy.cover is not None and copy.cover.back_text
    facts, sentence = _facts(copy, provider, progress)
    try:
        texts = MarketCopyWriter(provider, copy.config, back_text).write(
            copy.spec,
            in_page_order(copy.manifest, copy.ideas),
            copy.aplus,
            facts,
            sentence,
        )
    except ProviderError as e:
        raise ProviderFailedError([str(e)]) from e
    cost = costs.add("ideas", provider.model, texts.usage)
    book: BookMetadata = texts.book
    progress.info(f"Tytuł: {book.title}\nPodtytuł: {book.subtitle}")
    progress.info(f"Słowa kluczowe: {', '.join(book.keywords)}")
    progress.info(f"Koszt tekstów: {format_usd(cost)}.")
    warn(progress, texts.warnings)
    return texts, cost


def market_copy(
    config: AppConfig,
    request: MarketCopyRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
    converter: Converter = cmyk.converter_from,
) -> MarketCopyResult:
    """Cała kopia pod blokadą nowego katalogu. Teksty powstają, zanim cokolwiek trafi na dysk,
    więc po błędzie modelu katalogu nie ma. Nieudana okładka albo A+ nie kasuje książki: wynik
    jest wtedy niepełny, a ostrzeżenie mówi, czego brakuje."""
    level = check_log_level(config, request.resolve(config).input.log_level)
    copy = check_market_copy(config, request, converter)
    provider = text_provider(config, factory)
    costs = cost_tracker(config, copy.given, [provider.model])
    target = copy.target
    with (
        book_session(target, level),
        run_step(progress, StepTimer(), "market-copy", costs),
    ):
        progress.info(f"Kopia: {copy.source} ({copy.manifest.input.market}) → {target}")
        warn(progress, copy.notes)
        texts, cost = _write_texts(copy, provider, costs, progress)
        ideas = copy.ideas.model_copy(
            update={
                "book": texts.book,
                "keyword_history": [],
                "theme_check": _theme_check(copy),
            }
        )
        warn_keyword_support(progress, in_page_order(copy.manifest, ideas), copy.spec.pages, target)
        _copy_book_files(copy)
        write_json_atomic(target / IDEAS_FILE, ideas)
        writer = ManifestWriter(target, _copy_manifest(copy, ideas, provider, texts.usage, cost))
        _, geometry = book_layout(copy.config, copy.spec)
        title = ideas.book.title
        finalize_front(
            copy.config, copy.spec, writer, target, geometry, progress, "belongs_to", title
        )
        final = finalize_step(copy.config, target, None, progress)
        problems = [f"brakuje strony {name}" for name in [*final.missing, *final.failed_front]]

        writer = open_book(target)  # krok 3 zapisał własną kopię manifestu
        has_cover = _copy_cover(copy, writer, problems, progress)
        has_aplus = False
        if texts.aplus is not None and has_cover:
            try:
                problems += _make_aplus(copy, writer, ideas, texts.aplus, progress)
                has_aplus = True
            except (AplusError, AplusImageError, OSError) as e:
                writer.manifest.aplus = None
                writer.save()
                problems.append(f"A+ nie powstało: {e}")
        warn(progress, problems)
        log_event(
            _log,
            logging.INFO,
            "market_copy",
            source=str(copy.source),
            source_market=copy.manifest.input.market,
            market=copy.market,
            title=title,
            attempts=texts.attempts,
            cover=has_cover,
            aplus=has_aplus,
            cost_usd=cost,
        )
        progress.info(f"Kopia na rynek {copy.market}: {target}")
    return MarketCopyResult(
        book=target,
        market=copy.market,
        title=title,
        cost_usd=costs.spent,
        cover=has_cover,
        aplus=has_aplus,
        problems=problems,
    )


def _copy_cover(
    copy: _Copy, writer: ManifestWriter, problems: list[str], progress: Progress
) -> bool:
    if copy.cover is None or copy.cover_setup is None:
        return False
    again = f"zrób ją ponownie: kdp-studio cover {copy.target}"
    try:
        result = make_saved_cover(
            copy.config, copy.source, copy.cover, copy.target, writer, copy.cover_setup, progress
        )
    except AppError as e:
        problems += [*e.errors, again]
        return False
    if result.pdf is None:
        problems.append(f"{'; '.join(result.errors[:1])}; {again}")
        return False
    if copy.cover.selection_info is not None and writer.manifest.cover is not None:
        sheet = copy.cover.selection_info.contact_sheet
        _copy_files([copy.source / sheet], copy.target / COVER_DIR / RAW_DIR)
        writer.manifest.cover.selection_info = copy.cover.selection_info
        writer.save()
    return True
