"""Usługa nowej książki (FR-17 krok 1, FR-03, FR-20, FR-25 UI-6): pomysły, prompty i manifest.

`new_book()` to `kdp-studio ideas --theme …`: pomysły od modelu tekstowego (z weryfikacją,
FR-03a), prompty obrazu i manifest ze stronami `pending`, pod blokadą nowego katalogu książki.
`new_book_plan()` mówi to samo bez wywołań API (`ideas … --plan`, #90), a `check_new_book()`
sprawdza parametry jak krok, bez zapisu: UI pokazuje z nich błędy przy polach formularza.
`ideas_step()` i kontrole z tego modułu woła też `generate` w CLI, pod swoją blokadą.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import yaml

from kdp_studio.book_input import (
    DEFAULT_OUTPUT_DIR,
    BookInput,
    Resolved,
    source_errors,
)
from kdp_studio.characters import cast_ids, references
from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.diversity import DiversityLimits, diversity_report
from kdp_studio.pipeline.idea_review import DEFAULT_MAX_TOPUPS, IdeaReviewer
from kdp_studio.pipeline.ideas import DEFAULT_MAX_ATTEMPTS, IdeaGenerator
from kdp_studio.pipeline.manifest import (
    ImageProviderInfo,
    ManifestIdeas,
    ManifestInput,
    ManifestProviders,
    ManifestWriter,
    ProviderInfo,
)
from kdp_studio.pipeline.output import (
    IDEAS_FILE,
    PROMPTS_FILE,
    book_dir,
    write_bytes_atomic,
    write_json_atomic,
)
from kdp_studio.pipeline.plan import Estimator, PlanItem, StepPlan
from kdp_studio.pipeline.prompts import PromptBuilder
from kdp_studio.pipeline.worker import page_jobs
from kdp_studio.providers.base import ProviderError, TextProvider
from kdp_studio.services.common import Request, book_layout, book_session, check_log_level
from kdp_studio.services.description import write_description
from kdp_studio.services.errors import DataError, ProviderFailedError
from kdp_studio.services.fonts import warn_glyphs
from kdp_studio.services.front_matter import FrontChoice, first_page, front_choice
from kdp_studio.services.ideas import warn_keyword_support
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    cost_limit,
    cost_tracker,
    text_provider,
)
from kdp_studio.validation import InputValidationError, plural, validate_book_spec

_log = logging.getLogger(__name__)


# --- Parametry nowej książki ---------------------------------------------------------------------


def book_spec(config: AppConfig, resolved: Resolved, progress: Progress) -> BookSpec:
    """Parametry książki sprawdzone jak w FR-02; wszystkie błędy naraz jako DataError."""
    inp = resolved.input
    assert inp.format is not None and inp.pages is not None
    scenes = inp.scenes or []
    # Domyślne 30 stron nie jest sprzeczne z plikiem scen, podana liczba może być (FR-26).
    pages = len(scenes) if scenes and not resolved.given("pages") else inp.pages
    try:
        result = validate_book_spec(
            theme=inp.theme,
            age=inp.age,
            style=inp.style,
            format=inp.format,
            pages=pages,
            strict=bool(inp.strict),
            config=config,
            market=inp.market,
            instructions=inp.instructions,
            single_sided=inp.single_sided,
            scenes=scenes,
            characters=inp.characters or [],
        )
    except InputValidationError as e:
        raise DataError(source_errors(e.errors, resolved)) from e
    warn(progress, result.warnings)
    spec = result.spec
    progress.info(
        f"Parametry poprawne: '{spec.theme}', wiek {spec.age}, styl {spec.style}, "
        f"format {spec.format}, {plural(spec.pages, 'grafika', 'grafiki', 'grafik')} "
        f"({plural(spec.pages_in_book, 'strona', 'strony', 'stron')} książki, "
        f"druk {'jednostronny' if spec.single_sided else 'dwustronny'})."
    )
    if spec.characters:
        named = zip(cast_ids(spec.characters), references(spec.characters), strict=True)
        progress.info(
            "Bohaterowie (w nawiasie nazwa w scenach i promptach obrazu): "
            + ", ".join(f"{cast_id} ({reference})" for cast_id, reference in named)
            + "."
        )
    return spec


def new_book_dir(output_dir: Path, spec: BookSpec) -> Path:
    """Katalog nowej książki (FR-08); książka z pomysłami w nim to błąd danych."""
    target = book_dir(output_dir, spec)
    if (target / IDEAS_FILE).exists():
        raise DataError(
            [
                f"{target / IDEAS_FILE} już istnieje. Kontynuuj krokami "
                f"`kdp-studio images {target}` i `kdp-studio finalize {target}` "
                f"(albo `kdp-studio ideas {target} --redo …`), usuń katalog "
                "albo wybierz inny --output-dir"
            ]
        )
    return target


def manifest_input(
    spec: BookSpec, front: FrontChoice, resolved: Resolved, do_review: bool
) -> ManifestInput:
    """Skuteczne parametry nowej książki do manifestu (FR-20): wszystkie klucze schematu,
    ścieżki bezwzględne (manifest służy też za plik parametrów), użyty plik i nadpisania."""
    data = resolved.input.model_dump()
    if data.get("output_dir"):
        data["output_dir"] = str(Path(data["output_dir"]).resolve())
    cover = data.get("cover") or {}
    if cover.get("template"):
        cover["template"] = str(Path(cover["template"]).resolve())
    file = resolved.file
    data.update(
        theme=spec.theme,
        age=spec.age,
        style=spec.style,
        format=spec.format,
        pages=spec.pages,
        front_matter_pages=spec.front_matter_pages,
        market=spec.market,
        single_sided=spec.single_sided,
        review_ideas=do_review,
        copyright=front.copyright,
        copyright_owner=front.owner,
        first_page=front.first_page,
        instructions=front.instructions,
        config_file=None if file is None else file.info().model_dump(),
        overrides=resolved.overrides,
        logo_constraints=spec.logo_constraints,
        section_limits=True,
    )
    return ManifestInput.model_validate(data)


# --- Krok 1 ------------------------------------------------------------------------------------


def ideas_step(
    config: AppConfig,
    spec: BookSpec,
    target: Path,
    provider: TextProvider,
    do_review: bool,
    costs: CostTracker,
    front: FrontChoice,
    resolved: Resolved,
    progress: Progress,
) -> BookIdeas:
    """Pomysły, weryfikacja, prompty i manifest ze stronami `pending` (FR-17 krok 1), bez
    blokady i pomiaru czasu: `generate` robi to pod wspólną blokadą wszystkich kroków."""
    settings = config.settings
    if spec.scenes:
        scenes = plural(len(spec.scenes), "własną scenę", "własne sceny", "własnych scen")
        progress.info(
            f"Tłumaczę {scenes}, dopisuję zapas i metadane ({provider.name}, {provider.model})…"
        )
    else:
        progress.info(f"Generuję pomysły ({provider.name}, {provider.model})…")
    generator = IdeaGenerator(provider, config)
    try:
        ideas_result = generator.generate(spec)
    except ProviderError as e:
        raise ProviderFailedError([str(e)]) from e
    warn(progress, ideas_result.warnings)
    ideas = ideas_result.ideas
    usage = ideas_result.usage
    log_event(
        _log,
        logging.INFO,
        "ideas_generated",
        title=ideas.book.title,
        count=len(ideas.pages),
        attempts=ideas_result.attempts,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
    )
    progress.info(
        f"Tytuł: {ideas.book.title}\n"
        f"Pomysły: {len(ideas.pages)}, tokeny: {usage.input_tokens} wejście / "
        f"{usage.output_tokens} wyjście, {plural(ideas_result.attempts, 'próba', 'próby', 'prób')}."
    )
    _report_theme_check(ideas, progress)

    ideas_usage = usage
    if do_review:
        progress.info("Weryfikuję pomysły…")
        try:
            reviewed = IdeaReviewer(provider, config).review(spec, ideas, generator)
        except ProviderError as e:
            raise ProviderFailedError([str(e)]) from e
        warn(progress, reviewed.warnings)
        ideas = reviewed.ideas
        ideas_usage += reviewed.usage
        if ideas.review is not None:
            log_event(
                _log,
                logging.INFO,
                "ideas_reviewed",
                rejected=len(ideas.review.rejected),
                revised=len(ideas.review.revised),
                added=ideas.review.added,
                rounds=ideas.review.rounds,
                input_tokens=reviewed.usage.input_tokens,
                output_tokens=reviewed.usage.output_tokens,
            )
        _report_review(ideas, reviewed.usage.input_tokens, reviewed.usage.output_tokens, progress)
    else:
        # Bez weryfikacji tylko pomiar: rozkład trafia do ideas.json i do ostrzeżeń (FR-03b).
        diversity = diversity_report(
            ideas.pages[: spec.pages],
            DiversityLimits.from_config(spec, config, ideas.theme_anchors),
        )
        ideas = ideas.model_copy(update={"diversity": diversity})
        warn(progress, [f"różnorodność: {issue}" for issue in diversity.issues])
    _report_diversity(ideas, progress)
    warn_keyword_support(progress, ideas, spec.pages, target)

    write_json_atomic(target / IDEAS_FILE, ideas)
    reserve = len(ideas.pages) - spec.pages
    progress.info(
        f"Pomysły do książki: {plural(spec.pages, 'strona', 'strony', 'stron')} + "
        f"{plural(reserve, 'zapasowy', 'zapasowe', 'zapasowych')}. "
        f"Zapisano: {target / IDEAS_FILE}"
    )
    prompts = PromptBuilder(spec, config).build(ideas)
    write_json_atomic(target / PROMPTS_FILE, prompts)
    progress.info(f"Prompty obrazu: {len(prompts.pages)}. Zapisano: {target / PROMPTS_FILE}")

    cost = costs.add("ideas", provider.model, ideas_usage)
    progress.info(f"Koszt pomysłów: {format_usd(cost)}.")
    layout, _ = book_layout(config, spec)
    fmt = config.formats[spec.format]
    manifest = ManifestWriter.start(
        target,
        jobs=page_jobs(prompts, spec.pages),
        input=manifest_input(spec, front, resolved, do_review),
        providers=ManifestProviders(
            text=ProviderInfo(provider=provider.name, model=provider.model),
            image=ImageProviderInfo(
                provider=settings.providers.image,
                model=settings.models.image,
                quality=settings.image_quality,
                aspect=fmt.aspect,
            ),
        ),
        layout=layout,
        ideas=ManifestIdeas(
            count=len(ideas.pages),
            reserve=reserve,
            reviewed=do_review,
            usage=ideas_usage,
            cost_usd=cost,
            protected_terms=[] if ideas.theme_check is None else ideas.theme_check.names,
        ),
    )
    progress.info(f"Manifest: {manifest.path} (status: {manifest.manifest.status})")
    write_description(config, manifest, target, ideas.book, progress)
    log_event(
        _log,
        logging.INFO,
        "ideas_saved",
        pages=spec.pages,
        reserve=reserve,
        cost_usd=cost,
        diversity_issues=[] if ideas.diversity is None else ideas.diversity.issues,
    )
    return ideas


def _report_theme_check(ideas: BookIdeas, progress: Progress) -> None:
    """Chroniona nazwa w temacie (FR-21): ostrzeżenie z tematem ogólnym albo tryb wyjątku."""
    check = ideas.theme_check
    if check is None:
        return
    names = ", ".join(check.names)
    if check.mode == "public_domain":
        progress.info(
            f"Temat zawiera postać z domeny publicznej: {names} (rynek {check.market}, styl "
            f"{check.style}; źródło {check.source}, sprawdzone {check.checked}). Imiona mogą "
            "być tylko w tytułach stron."
        )
        return
    generic = f": „{check.generic_theme}”" if check.generic_theme else ""
    warn(
        progress,
        [f"Temat zawiera chronioną nazwę: {names}. Książka powstanie dla tematu ogólnego{generic}"],
    )


def _counts(values: dict[str, int], suffix: str = " ") -> str:
    return ", ".join(f"{value}{suffix}{count}" for value, count in values.items()) or "-"


def _report_diversity(ideas: BookIdeas, progress: Progress) -> None:
    report = ideas.diversity
    if report is None:
        return
    fixes = ""
    if report.moved_from_reserve or report.revised:
        fixes = (
            f" Wyrównanie: zamieniono z zapasem {report.moved_from_reserve}, "
            f"poprawiono {report.revised}."
        )
    progress.info(
        f"Różnorodność ({plural(report.pages, 'strona', 'strony', 'stron')}): "
        f"postacie {_counts(report.characters, '×')}; "
        f"czynności {_counts(report.actions)}; miejsca {_counts(report.settings)}; "
        f"przedmioty {_counts(report.elements)}.{fixes}"
    )
    if report.cast:
        progress.info(f"  strony z bohaterami: {_counts(report.cast)}")
    if ideas.theme_anchors:
        progress.info(f"  motywy tematu bez limitu: {', '.join(ideas.theme_anchors)}")


def _report_review(
    ideas: BookIdeas, input_tokens: int, output_tokens: int, progress: Progress
) -> None:
    review = ideas.review
    if review is None:
        return
    progress.info(
        f"Weryfikacja: odrzucono {len(review.rejected)}, poprawiono {len(review.revised)}, "
        f"dogenerowano {review.added} ({plural(review.rounds, 'runda', 'rundy', 'rund')}), "
        f"tokeny: {input_tokens} wejście / {output_tokens} wyjście."
    )
    for rejected in review.rejected:
        progress.info(f"  odrzucony: {rejected.title} ({rejected.reason})")
    if review.flagged:
        progress.info(f"  uwagi do Twoich scen: {len(review.flagged)} (sceny zostają bez zmian)")
    for revised in review.revised:
        progress.info(f"  poprawiony: {revised.original_title} → {revised.id} ({revised.reason})")


# --- Usługa dla CLI i UI ----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class NewBookRequest(Request):
    """Parametry nowej książki z flag albo formularza (`values`) i z pliku parametrów
    (`config_file`, FR-20), nad wartościami z `settings.yaml`."""


@dataclass(frozen=True)
class NewBook:
    """Sprawdzone parametry nowej książki, przed pierwszym wywołaniem API."""

    resolved: Resolved
    spec: BookSpec
    front: FrontChoice
    target: Path
    review: bool


@dataclass(frozen=True)
class NewBookResult:
    book: Path
    title: str
    pages: int
    reserve: int  # zapasowe pomysły dla QA
    cost_usd: float

    @property
    def complete(self) -> bool:
        return True


def check_new_book(config: AppConfig, request: NewBookRequest, progress: Progress) -> NewBook:
    """Wszystkie kontrole kroku 1 bez wywołań API i bez zapisu; zły parametr to DataError
    z komunikatami FR-02 (`--pages: …`), po których UI rozpoznaje pole formularza."""
    resolved = request.resolve(config)
    inp = resolved.input
    check_log_level(config, inp.log_level)
    spec = book_spec(config, resolved, progress)
    front = front_choice(
        config,
        spec.market,
        inp.copyright,
        inp.copyright_owner,
        inp.instructions,
        first_page(config, inp.first_page),
    )
    target = new_book_dir(Path(inp.output_dir or DEFAULT_OUTPUT_DIR), spec)
    return NewBook(resolved, spec, front, target, bool(inp.review_ideas))


def new_book(
    config: AppConfig,
    request: NewBookRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> NewBookResult:
    """Krok 1 nowej książki pod blokadą jej katalogu (FR-17)."""
    resolved = request.resolve(config)
    if resolved.file is not None:
        progress.info(f"Plik parametrów książki: {resolved.file.path}")
    level = check_log_level(config, resolved.input.log_level)
    book = check_new_book(config, request, progress)
    warn_glyphs(config, book.spec.market, progress)
    provider = text_provider(config, factory)
    costs = cost_tracker(config, resolved.input.max_cost, [provider.model])
    with book_session(book.target, level), run_step(progress, StepTimer(), "ideas", costs):
        ideas = ideas_step(
            config,
            book.spec,
            book.target,
            provider,
            book.review,
            costs,
            book.front,
            book.resolved,
            progress,
        )
    return NewBookResult(
        book=book.target,
        title=ideas.book.title,
        pages=book.spec.pages,
        reserve=len(ideas.pages) - book.spec.pages,
        cost_usd=costs.spent,
    )


def new_book_plan(config: AppConfig, request: NewBookRequest, progress: Progress) -> StepPlan:
    """Plan kroku 1 z szacowanym kosztem (#90): te same kontrole co krok, bez wywołań API
    i bez zapisu. Pomysły to jedno wywołanie modelu tekstowego (z ponowieniem przy złej
    odpowiedzi); weryfikacja (FR-03a) to jedno wywołanie, a z dopisywaniem odrzuconych
    pomysłów i wyrównaniem różnorodności najwyżej kilka."""
    book = check_new_book(config, request, progress)
    settings = config.settings
    model = settings.models.text
    limit = cost_limit(config, book.resolved.input.max_cost, [model])
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    if book.spec.scenes:  # FR-26: model tłumaczy sceny użytkownika, a nie wymyśla nowych
        scenes = plural(len(book.spec.scenes), "własna scena", "własne sceny", "własnych scen")
        first = PlanItem(
            name="tłumaczenie scen",
            reason=f"{scenes}, zapas dla QA, metadane i opis",
            calls=[estimator.call("text", model, 1, DEFAULT_MAX_ATTEMPTS)],
        )
    else:
        first = PlanItem(
            name="pomysły",
            reason=f"{plural(book.spec.pages, 'strona', 'strony', 'stron')} z zapasem, "
            "metadane i opis",
            calls=[estimator.call("text", model, 1, DEFAULT_MAX_ATTEMPTS)],
        )
    items = [first]
    if book.review:
        # Ocena, potem do DEFAULT_MAX_TOPUPS rund (nowe pomysły i ich ocena) i wyrównanie.
        top = 1 + 2 * DEFAULT_MAX_TOPUPS + 1
        items.append(
            PlanItem(
                name="weryfikacja",
                reason="ocena pomysłów, dopisanie odrzuconych i wyrównanie różnorodności",
                calls=[estimator.call("text", model, 1, top)],
            )
        )
    notes = [f"Nowa książka: {book.target}."]
    if not book.review:
        notes.append("Bez weryfikacji pomysłów: różnorodność jest tylko mierzona.")
    return StepPlan(
        step="ideas",
        book=str(book.target),
        items=items,
        notes=notes,
        book_cost_usd=0.0,
        limit_usd=limit,
    )


# --- Plik parametrów z formularza UI (FR-20) ------------------------------------------------------


def write_book_file(
    path: Path, values: BookInput, character_files: Sequence[Path | None] = ()
) -> Path:
    """Plik parametrów książki (FR-20) z wartości formularza, atomowo. Ścieżki zapisuje
    względem katalogu pliku, jak w pliku pisanym ręcznie; `load_book_file()` je odtworzy.
    `character_files[i]` to plik z biblioteki bohaterów (UI-10), z którego pochodzi bohater
    `i`: plik parametrów wskazuje go wtedy jako `file:` zamiast powtarzać opis."""
    data = values.model_dump(mode="json", exclude_none=True)
    base = path.resolve().parent

    def relative(target: str | Path) -> str:
        return Path(os.path.relpath(Path(target).resolve(), base)).as_posix()

    if values.output_dir is not None:
        data["output_dir"] = relative(values.output_dir)
    for number, file in enumerate(character_files):
        if file is not None and number < len(data.get("characters", [])):
            data["characters"][number] = {"file": relative(file)}
    text = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    write_bytes_atomic(path, text.encode("utf-8"))
    return path
