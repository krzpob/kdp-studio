"""Usługa dodawania stron do gotowej książki (FR-32, `kdp-studio pages`, D11).

`add_pages()` dopisuje nowe strony na końcu książki: pomysły najpierw z zapasu (bez wywołań
API), brakujące od modelu tekstowego z przeglądem (FR-03a) i podpowiedziami różnorodności
(FR-03b), jak `ideas --redo`; zapas jest potem uzupełniany do pełnego dla nowej liczby stron.
Książka z własnymi scenami (FR-26) dostaje nowe strony tylko z nowych scen autora (jedno
wywołanie tłumaczące). Nowe strony są `pending`: grafiki robi potem zwykły krok `images`.

`add_pages_plan()` mówi to samo bez wywołań API i bez zapisu (`--plan`, #90), razem ze
skutkami dla reszty książki (margines przy grzbiecie, okładka, cena, A+, kopie na rynki).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from kdp_studio.book_input import Resolved
from kdp_studio.config import AppConfig
from kdp_studio.models import PAGES_MAX, BookIdeas, BookSpec, PageIdea, UserScene
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.book import (
    LOCK_FILE,
    assigned_manifest,
    never_generated,
    spec_from_manifest,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.diversity import DiversityLimits, diversity_report
from kdp_studio.pipeline.idea_review import DEFAULT_MAX_TOPUPS, IdeaReviewer, next_idea_number
from kdp_studio.pipeline.ideas import DEFAULT_MAX_ATTEMPTS, IdeaGenerator, reserve_count
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import Manifest, ManifestPage, ManifestWriter
from kdp_studio.pipeline.output import IDEAS_FILE, PROMPTS_FILE, page_name, write_json_atomic
from kdp_studio.pipeline.plan import Estimator, PlanItem, StepPlan, cover_items
from kdp_studio.pipeline.prompts import PromptBuilder
from kdp_studio.pipeline.protected import book_names
from kdp_studio.providers.base import ProviderError, TextProvider, Usage
from kdp_studio.services.common import (
    Request,
    book_layout,
    book_session,
    check_log_level,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.errors import BookBusyError, DataError, ProviderFailedError
from kdp_studio.services.ideas import assignment_errors, warn_keyword_support
from kdp_studio.services.price import book_quote
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    given_limit,
    save_limit,
    text_provider,
)
from kdp_studio.validation import check_characters, check_page_count, check_protected, plural

_log = logging.getLogger(__name__)

ADD = "--add"
PAGES = "--pages"
SCENES = "--add-scenes"
BUSY = (
    "w katalogu książki trwa inny krok (plik {lock}); dodaj strony, gdy się skończy. Jeśli "
    "żaden nie działa, usuń ten plik"
)


@dataclass(frozen=True, kw_only=True)
class AddPagesRequest(Request):
    """Jedno z: `add` (liczba nowych stron), `pages` (docelowa liczba grafik) albo `scenes`
    (nowe sceny autora, tylko dla książki z własnymi scenami). Z `values` liczą się
    `review_ideas` (domyślnie jak przy kroku 1), `max_cost` i `log_level`."""

    book: Path
    add: int | None = None
    pages: int | None = None
    scenes: list[UserScene] | None = None


@dataclass(frozen=True)
class AddPagesResult:
    pages: list[str]  # nazwy nowych stron
    from_reserve: list[str]  # id pomysłów z zapasu, które dostały strony
    new_ideas: list[str]  # id nowych pomysłów (od modelu albo sceny autora) na strony
    reserve_added: int  # nowe pomysły zapasowe
    pages_before: int
    pages_after: int
    cost_usd: float  # koszt tego uruchomienia
    notes: list[str] = field(default_factory=list)  # skutki dla reszty książki

    @property
    def complete(self) -> bool:
        return True


@dataclass(frozen=True)
class _Setup:
    """Wszystko, co krok i plan liczą bez wywołań API."""

    manifest: Manifest
    ideas: BookIdeas  # strony książki w kolejności stron, potem zapas
    old: BookSpec
    new: BookSpec  # z nową liczbą stron (i nowymi scenami)
    added: int
    from_reserve: list[PageIdea]
    needed: int  # nowe strony bez pomysłu z zapasu: pomysły od modelu
    reserve_topup: int  # nowe pomysły zapasowe do pełnego zapasu
    scenes: list[UserScene]
    review: bool

    @property
    def wanted(self) -> int:
        """Nowe pomysły od modelu (dla książki z własnymi scenami tylko zapas)."""
        return self.needed + self.reserve_topup

    @property
    def api_call(self) -> bool:
        return bool(self.scenes) or self.wanted > 0


def _review_flag(resolved: Resolved) -> bool | None:
    return resolved.input.review_ideas if resolved.given("review_ideas") else None


def _count_errors(request: AddPagesRequest, own_scenes: bool, old: int) -> tuple[int, list[str]]:
    """Liczba nowych stron z żądania i błędy samego żądania."""
    given = [
        flag
        for flag, value in ((ADD, request.add), (PAGES, request.pages), (SCENES, request.scenes))
        if value is not None
    ]
    if len(given) > 1:
        return 0, [f"{' i '.join(given)} naraz: podaj tylko jedno"]
    if own_scenes and request.scenes is None:
        return 0, [
            f"{given[0] if given else ADD}: książka ma własne sceny (FR-26), więc nowe strony "
            f"powstają tylko z nowych scen: {SCENES} plik.yaml"
        ]
    if request.scenes is not None:
        if not own_scenes:
            return 0, [f"{SCENES}: książka nie ma własnych scen; podaj {ADD} N"]
        if not request.scenes:
            return 0, [f"{SCENES}: lista scen jest pusta"]
        return len(request.scenes), []
    if request.add is not None:
        if request.add < 1:
            return 0, [f"{ADD}: podaj co najmniej 1 (podano {request.add})"]
        return request.add, []
    if request.pages is not None:
        if request.pages <= old:
            return 0, [
                f"{PAGES}: książka ma już {plural(old, 'grafikę', 'grafiki', 'grafik')}; podaj "
                "większą liczbę (usuwania stron nie ma)"
            ]
        return request.pages - old, []
    return 0, [f"podaj {ADD} N (nowe strony) albo {PAGES} M (docelowa liczba grafik)"]


def _limit_errors(config: AppConfig, old: BookSpec, total: int, flag: str) -> list[str]:
    """FR-02 dla nowej liczby grafik i odmowa przejścia przez 100 grafik (nazwy stron)."""
    if total > PAGES_MAX:
        return [
            f"{flag}: książka miałaby {plural(total, 'grafikę', 'grafiki', 'grafik')}, "
            f"a limit to {PAGES_MAX} (FR-02)"
        ]
    errors, _ = check_page_count(
        total, old.front_matter_pages, old.single_sided, config, old.format
    )
    errors = [flag + e.removeprefix("--pages") for e in errors]
    width_old, width_new = len(page_name(old.pages, old.pages)), len(page_name(total, total))
    if width_old != width_new:
        errors.append(
            f"{flag}: przy {total} grafikach nazwy stron mają trzy cyfry (page_007 zamiast "
            f"page_07), więc wszystkie pliki starych stron musiałyby zmienić nazwy. Tego "
            "jeszcze nie ma: zostań przy najwyżej 99 grafikach albo zrób nową książkę"
        )
    return errors


def max_new_pages(config: AppConfig, manifest: Manifest) -> int:
    """Najwięcej nowych stron, jakie FR-32 pozwoli dodać (limity FR-02 i nazwy stron); dla
    pola liczby stron w UI. Bez kontroli publikacji i zapasu."""
    old = spec_from_manifest(manifest)
    allowed = 0
    for total in range(old.pages + 1, PAGES_MAX + 1):
        if _limit_errors(config, old, total, ADD):
            break
        allowed = total - old.pages
    return allowed


def _scene_errors(config: AppConfig, old: BookSpec, scenes: Sequence[UserScene]) -> list[str]:
    """Bohaterowie (FR-27) i chronione nazwy (FR-21) w nowych scenach, przed API."""
    errors, _ = check_characters(old.characters, scenes)
    protected, _ = check_protected(
        theme=old.theme,
        market=old.market,
        style=old.style,
        config=config,
        strict=False,
        characters=old.characters,
        scenes=scenes,
    )
    return [
        SCENES + e.removeprefix("--scenes")
        for e in [*errors, *protected]
        if e.startswith("--scenes")
    ]


def _setup(
    config: AppConfig, request: AddPagesRequest, review: bool | None, manifest: Manifest
) -> _Setup:
    """Kontrole bez wywołań API, wspólne dla kroku i planu (kod 1)."""
    old = spec_from_manifest(manifest)
    published = manifest.published
    if published is not None:
        raise DataError(
            [
                f"książka jest opublikowana (ASIN {published.asin}): w KDP zmiana liczby stron to "
                "nowe wydanie, nie poprawka. Zrób nową książkę albo kopię (kdp-studio "
                "market-copy) i dodaj strony tam"
            ]
        )
    own_scenes = bool(old.scenes)
    added, errors = _count_errors(request, own_scenes, old.pages)
    if errors:
        raise DataError(errors)
    flag = SCENES if request.scenes is not None else (PAGES if request.pages else ADD)
    total = old.pages + added
    scenes = list(request.scenes or [])
    errors = _limit_errors(config, old, total, flag) + _scene_errors(config, old, scenes)
    if errors:
        raise DataError(errors)

    ideas = load_book_ideas(request.book)
    if problems := assignment_errors(manifest, ideas):
        raise DataError(problems)
    assigned = assigned_manifest(manifest, ideas)
    by_id = {idea.id: idea for idea in ideas.pages}
    book = [by_id[p.idea_id] for p in assigned.pages]
    used = {idea.id for idea in book}
    tried = {r.idea_id for p in manifest.pages for r in p.rejected}
    names = book_names(config, old, ideas.theme_check)
    rest = [idea for idea in ideas.pages if idea.id not in used]
    clean = [i for i in rest if i.id not in tried and not names.idea_problems(i)]
    taken = [] if own_scenes else clean[:added]
    picked = {idea.id for idea in taken}
    ordered = ideas.model_copy(
        update={"pages": [*book, *taken, *(i for i in rest if i.id not in picked)]}
    )
    new = old.model_copy(update={"pages": total, "scenes": (*old.scenes, *scenes)})
    topup = max(0, reserve_count(total, config.settings.reserve_ratio) - (len(clean) - len(taken)))
    return _Setup(
        manifest=manifest,
        ideas=ordered,
        old=old,
        new=new,
        added=added,
        from_reserve=taken,
        needed=0 if own_scenes else added - len(taken),
        reserve_topup=topup,
        scenes=scenes,
        review=manifest.input.review_ideas if review is None else review,
    )


def _check_free(target: Path) -> None:
    """Krok w toku (blokada książki) to odmowa przed API, także w planie."""
    if (target / LOCK_FILE).exists():
        raise BookBusyError([BUSY.format(lock=LOCK_FILE)])


# --- Skutki dla reszty książki -----------------------------------------------------------------


def effects(config: AppConfig, setup: _Setup, target: Path) -> list[str]:
    """Co zmiana liczby stron znaczy dla gotowych części książki (bez API, FR-32)."""
    manifest = setup.manifest
    old_layout = manifest.layout
    new_layout, _ = book_layout(config, setup.new)
    old_total, new_total = old_layout.pages_in_book, new_layout.pages_in_book
    notes = [f"Książka będzie miała {new_total} stron zamiast {old_total}."]
    if new_layout.margin_in != old_layout.margin_in:
        notes.append(
            f'Margines przy grzbiecie rośnie z {old_layout.margin_in:g}" do '
            f'{new_layout.margin_in:g}" (tabela KDP): finalize przeliczy wszystkie strony, '
            "bez kosztu."
        )
    else:
        notes.append("Margines przy grzbiecie bez zmian: gotowe strony zostają.")
    if manifest.cover is not None:
        notes.append(_cover_note(config, manifest, old_total, new_total, target))
    if manifest.interior is not None or (target / INTERIOR_FILE).is_file():
        notes.append(
            f"{INTERIOR_FILE} zostanie usunięty (nie pasuje do nowej liczby stron); powstanie "
            "w finalize, gdy wszystkie strony będą gotowe."
        )
    notes += _price_notes(config, manifest, setup.new.pages)
    if manifest.description is not None or manifest.aplus is not None:
        notes.append(
            "Fakty z liczbą grafik w description.html przeliczy finalize"
            + (", w A+ ponowny krok aplus (bez modelu, teksty bez zmian)" if manifest.aplus else "")
            + "."
        )
    copies = market_copies(target)
    if copies:
        notes.append(
            f"Kopie na inne rynki ({', '.join(copies)}) to osobne książki: strony trzeba dodać "
            "w każdej z nich."
        )
    return notes


def _cover_note(
    config: AppConfig, manifest: Manifest, old_total: int, new_total: int, target: Path
) -> str:
    settings = config.settings
    spine = max(settings.cover.spine_text_min_pages, settings.kdp_cover.spine_text_kdp_min_pages)
    text = f"; od {spine} stron grzbiet dostaje tytuł" if old_total < spine <= new_total else ""
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    models = settings.models
    try:
        items = cover_items(
            estimator,
            image=models.image if manifest.cover is not None and manifest.cover.front else None,
            vision=models.vision if settings.cover.select_pages or settings.cover.qa else None,
            quality=settings.image_quality,
            select=settings.cover.select_pages,
            qa=settings.cover.qa,
            outpaint=settings.cover.outpaint,
            max_retries=settings.cover.max_retries,
        )
    except KeyError:  # model bez ceny: krok cover i tak go zgłosi
        items = []
    cost = sum(i.cost_usd for i in items)
    high = sum(i.max_cost_usd for i in items)
    price = (
        f", szacunkowo {format_usd(cost)}" + (f"–{format_usd(high)}" if high > cost else "")
        if items
        else ""
    )
    return (
        f"Okładka jest dla {old_total} stron: grzbiet się zmieni{text}. Zrób ją od nowa "
        f"(kdp-studio cover {target}{price})."
    )


def _price_notes(config: AppConfig, manifest: Manifest, images: int) -> list[str]:
    before, after = book_quote(config, manifest), book_quote(config, manifest, images)
    if before is None or after is None:
        return []
    a, b = before.quote, after.quote
    notes = [
        f"Cena minimalna ({a.market}): {a.min_price} → {b.min_price} {b.currency} "
        f"(druk {a.cost_display} → {b.cost_display})."
    ]
    if before.fixed_cost and not after.fixed_cost:
        notes.append(
            f"Książka przekracza {after.fixed_cost_max_pages} stron: koszt druku rośnie z każdą "
            "kolejną stroną."
        )
    return notes


def market_copies(target: Path) -> list[str]:
    """Kopie tej książki na inne rynki (FR-29) w tym samym katalogu książek."""
    original = str(target.resolve())
    copies = []
    for path in sorted(target.parent.glob("*/manifest.json")):
        if path.parent == target:
            continue
        try:
            source = ManifestWriter.load(path.parent).manifest.source
        except Exception:
            continue
        if source is not None and source.book == original:
            copies.append(path.parent.name)
    return copies


# --- Plan --------------------------------------------------------------------------------------


def add_pages_plan(config: AppConfig, request: AddPagesRequest) -> StepPlan:
    """Plan `pages` z szacowanym kosztem i skutkami: te same kontrole co krok, bez wywołań
    API, bez blokady i bez zmian w plikach."""
    resolved = request.resolve(config)
    check_log_level(config, resolved.input.log_level)
    manifest = open_book(request.book).manifest
    setup = _setup(config, request, _review_flag(resolved), manifest)
    _check_free(request.book)
    settings = config.settings
    model = settings.models.text
    given = given_limit(resolved)
    limit = cost_limit(config, book_limit(config, manifest, given), [model])
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    review = 1 if setup.review else 0
    items = []
    if setup.scenes:
        judge = review if setup.reserve_topup else 0
        items.append(
            PlanItem(
                name="tłumaczenie scen",
                reason=f"{plural(len(setup.scenes), 'nowa scena', 'nowe sceny', 'nowych scen')}"
                + (f", zapas +{setup.reserve_topup}" if setup.reserve_topup else "")
                + (", z weryfikacją zapasu" if judge else ""),
                calls=[estimator.call("text", model, 1 + judge, DEFAULT_MAX_ATTEMPTS + judge)],
            )
        )
    elif setup.wanted:
        per_round = 1 + review
        items.append(
            PlanItem(
                name="nowe pomysły",
                reason=f"{setup.needed} na strony, {setup.reserve_topup} do zapasu"
                + (", z weryfikacją" if review else ", bez weryfikacji"),
                calls=[
                    estimator.call("text", model, per_round, per_round * (1 + DEFAULT_MAX_TOPUPS))
                ],
            )
        )
    notes = _plan_notes(setup) + _images_note(config, setup) + effects(config, setup, request.book)
    return StepPlan(
        step="pages",
        book=str(request.book),
        items=items,
        notes=notes,
        book_cost_usd=manifest.cost_usd,
        limit_usd=limit,
    )


def _new_names(setup: _Setup) -> list[str]:
    total = setup.new.pages
    return [page_name(n, total) for n in range(setup.old.pages + 1, total + 1)]


def _plan_notes(setup: _Setup) -> list[str]:
    names = _new_names(setup)
    span = names[0] if len(names) == 1 else f"{names[0]}–{names[-1]}"
    notes = [
        f"Nowe strony: {span} ({setup.old.pages} → "
        f"{plural(setup.new.pages, 'grafika', 'grafiki', 'grafik')}), status pending."
    ]
    if setup.from_reserve:
        ids = ", ".join(idea.id for idea in setup.from_reserve)
        notes.append(f"Pomysły z zapasu, bez kosztu: {ids}.")
    if setup.needed:
        notes.append(
            f"Brakujące pomysły na strony ({setup.needed}) wymyśli model tekstowy"
            + (" z weryfikacją." if setup.review else ".")
        )
    if setup.scenes:
        notes.append(f"Twoje sceny zostaną przetłumaczone i dopisane jako strony {span}.")
    if setup.reserve_topup:
        notes.append(f"Zapas na strony odrzucone przez QA dostanie {setup.reserve_topup} pomysłów.")
    return notes


def _images_note(config: AppConfig, setup: _Setup) -> list[str]:
    image = setup.manifest.providers.image
    estimator = Estimator(config.settings.api_pricing, config.settings.cost_estimate)
    try:
        unit = estimator.unit_cost("image", image.model, image.quality)
    except KeyError:
        return []
    return [
        f"Grafiki nowych stron zrobi potem krok images: {setup.added} × ~{format_usd(unit)} = "
        f"~{format_usd(setup.added * unit)} (bez QA)."
    ]


# --- Krok --------------------------------------------------------------------------------------


def add_pages(
    config: AppConfig,
    request: AddPagesRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> AddPagesResult:
    """Dodaje strony pod blokadą książki (FR-32). Bez wywołań API, gdy zapas wystarcza na
    strony i na pełny zapas."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    review = _review_flag(resolved)
    target = request.book
    manifest = open_book(target).manifest
    setup = _setup(config, request, review, manifest)  # błędy danych przed dostawcą
    _check_free(target)
    provider = text_provider(config, factory) if setup.api_call else None
    given = given_limit(resolved)
    costs = None
    if provider is not None:
        limit = book_limit(config, manifest, given)
        costs = cost_tracker(config, limit, [provider.model], manifest.cost_usd)
    with book_session(target, level):
        writer = open_book(target)  # pod blokadą: stan sprzed chwili mógł się zmienić
        save_limit(config, writer, given, progress)
        setup = _setup(config, request, review, writer.manifest)
        with run_step(progress, StepTimer(), "pages", costs):
            return _add_step(config, request, setup, writer, provider, costs, progress)


def _add_step(
    config: AppConfig,
    request: AddPagesRequest,
    setup: _Setup,
    writer: ManifestWriter,
    provider: TextProvider | None,
    costs: CostTracker | None,
    progress: Progress,
) -> AddPagesResult:
    target = request.book
    notes = effects(config, setup, target)  # przed zmianą manifestu i plików
    ideas = setup.ideas
    new, old = setup.new, setup.old
    usage = Usage()
    fresh: list[PageIdea] = []  # pomysły na nowe strony spoza zapasu
    spare: list[PageIdea] = []  # nowe pomysły zapasowe
    warnings: list[str] = []
    if setup.from_reserve:
        progress.info(
            "Pomysły z zapasu na nowe strony: "
            + ", ".join(f"{i.id} ({i.title})" for i in setup.from_reserve)
        )
    try:
        if provider is not None and setup.scenes:
            progress.info(
                f"Tłumaczę {plural(len(setup.scenes), 'nową scenę', 'nowe sceny', 'nowych scen')}"
                f" ({provider.name}, {provider.model})…"
            )
            more = IdeaGenerator(provider, config).more_scenes(
                new,
                setup.scenes,
                setup.reserve_topup,
                ideas.pages,
                next_idea_number(ideas.pages),
                ideas.theme_check,
            )
            usage += more.usage
            fresh, spare = more.scenes, more.reserve
            if spare and setup.review:
                reviewer = IdeaReviewer(provider, config)
                spare, trail, call_usage = reviewer.review_new(
                    new, ideas, spare, [*ideas.pages, *fresh]
                )
                usage += call_usage
                ideas = ideas.model_copy(update={"review": trail})
            if len(spare) < setup.reserve_topup:
                warnings.append(
                    f"zapas na odrzucone strony uzupełniony o {len(spare)} pomysłów zamiast "
                    f"{setup.reserve_topup}"
                )
        elif provider is not None:
            progress.info(
                f"Wymyślam {plural(setup.wanted, 'nowy pomysł', 'nowe pomysły', 'nowych pomysłów')}"
                f" ({setup.needed} na strony, {setup.reserve_topup} do zapasu; {provider.name}, "
                f"{provider.model})…"
            )
            result = IdeaReviewer(provider, config).extend(
                new,
                ideas,
                setup.needed,
                setup.wanted,
                IdeaGenerator(provider, config),
                review=setup.review,
            )
            usage += result.usage
            fresh, spare, warnings = result.pages, result.reserve, list(result.warnings)
            ideas = ideas.model_copy(update={"review": result.review})
    except ProviderError as e:
        raise ProviderFailedError([str(e)]) from e

    book_count = old.pages
    pages = [*ideas.pages[:book_count], *setup.from_reserve, *fresh]
    rest = ideas.pages[book_count + len(setup.from_reserve) :]
    ideas = ideas.model_copy(update={"pages": [*pages, *rest, *spare]})
    limits = DiversityLimits.from_config(new, config, ideas.theme_anchors)
    diversity = diversity_report(pages, limits)
    ideas = ideas.model_copy(update={"diversity": diversity})
    warnings += [f"różnorodność: {issue}" for issue in diversity.issues]
    warn(progress, warnings)
    warn_keyword_support(progress, ideas, new.pages, target)

    cost = 0.0
    if provider is not None and costs is not None:
        cost = costs.add("ideas", provider.model, usage)
    write_json_atomic(target / IDEAS_FILE, ideas)
    builder = PromptBuilder(new, config)
    write_json_atomic(target / PROMPTS_FILE, builder.build(ideas))
    names = _new_names(setup)
    _record(writer, setup, ideas, pages[book_count:], names, builder, config)
    if provider is not None:
        writer.add_ideas_cost(usage, cost)
    (target / INTERIOR_FILE).unlink(missing_ok=True)
    log_event(
        _log,
        logging.INFO,
        "pages_added",
        before=old.pages,
        after=new.pages,
        from_reserve=[i.id for i in setup.from_reserve],
        new_ideas=[i.id for i in fresh],
        reserve_added=len(spare),
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=cost,
    )
    for name, idea in zip(names, pages[book_count:], strict=True):
        progress.info(f"  {name}: {idea.id}: {idea.title}")
    progress.info(
        f"Zapisano: {target / IDEAS_FILE} i {target / 'manifest.json'}; książka ma "
        f"{plural(new.pages, 'grafikę', 'grafiki', 'grafik')}"
        + (f", koszt {format_usd(cost)}" if provider is not None else ", bez kosztu")
        + f". Grafiki nowych stron: kdp-studio images {target}"
    )
    for note in notes:
        progress.info(f"  {note}")
    return AddPagesResult(
        pages=names,
        from_reserve=[i.id for i in setup.from_reserve],
        new_ideas=[i.id for i in fresh],
        reserve_added=len(spare),
        pages_before=old.pages,
        pages_after=new.pages,
        cost_usd=cost,
        notes=notes,
    )


def _record(
    writer: ManifestWriter,
    setup: _Setup,
    ideas: BookIdeas,
    page_ideas: Sequence[PageIdea],
    names: Sequence[str],
    builder: PromptBuilder,
    config: AppConfig,
) -> None:
    """Manifest z nową liczbą stron: `input`, `layout`, nowe strony `pending` i status."""
    manifest = writer.manifest
    image = manifest.providers.image
    first = setup.old.pages + 1
    writer.add_pages(
        [
            ManifestPage(
                page=number,
                name=name,
                idea_id=idea.id,
                provider=image.provider,
                model=image.model,
                prompt=builder.page_prompt(idea).prompt,
            )
            for number, (name, idea) in enumerate(zip(names, page_ideas, strict=True), start=first)
        ]
    )
    if manifest.input.pages_before_added is None:
        manifest.input.pages_before_added = manifest.input.pages
    manifest.input.pages = setup.new.pages
    if setup.scenes:
        manifest.input.scenes = [*(manifest.input.scenes or []), *setup.scenes]
    manifest.layout, _ = book_layout(config, setup.new)
    manifest.ideas.count = len(ideas.pages)
    manifest.ideas.reserve = len(ideas.pages) - setup.new.pages
    manifest.interior = None
    if manifest.status == "ideas_ready" and never_generated(manifest):
        writer.save()  # przed pierwszą grafiką książka czeka na krok grafik jak po kroku 1
    else:
        writer.update_status()
