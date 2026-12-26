"""Interfejs wiersza poleceń (spec §9)."""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import IntEnum
from importlib.util import find_spec
from pathlib import Path
from typing import Annotated, Any, NoReturn, cast, get_args

import typer
from dotenv import load_dotenv

from kdp_studio.book_input import (
    DEFAULT_FORMAT,
    DEFAULT_OUTPUT_DIR,
    AplusBookInput,
    BookInput,
    BookInputError,
    CoverInput,
    LoadedFile,
    Resolved,
    SectionInput,
    load_book_file,
    load_scenes,
    parse_character_flags,
    resolve_input,
)
from kdp_studio.config import (
    COLOR_HELP,
    MAX_CONCURRENCY,
    AplusLayout,
    AppConfig,
    CmykSettings,
    ImageQuality,
)
from kdp_studio.models import (
    MAX_CHARACTERS,
    BookSpec,
    Character,
    KeywordHistory,
    UserScene,
)
from kdp_studio.observability import (
    LOG_LEVELS,
    StepTimer,
    format_duration,
    log_event,
    progress_bar,
)
from kdp_studio.pipeline import cmyk
from kdp_studio.pipeline.belongs_to import (
    FRONT_NAME,
)
from kdp_studio.pipeline.book import (
    BookError,
    in_page_order,
    load_ideas,
    spec_from_manifest,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.keywords import KeywordWriter
from kdp_studio.pipeline.manifest import (
    MANIFEST_FILE,
    Manifest,
)
from kdp_studio.pipeline.output import (
    IDEAS_FILE,
    RAW_DIR,
    write_json_atomic,
)
from kdp_studio.pipeline.plan import (
    CALL_LABELS,
    CallKind,
    Estimator,
    ImageCalls,
    PlanItem,
    PlannedCall,
    StepPlan,
    total_calls,
)
from kdp_studio.profiles import PROFILE_KINDS, ProfileKind, format_profiles
from kdp_studio.providers.base import (
    ImageProvider,
    ProviderError,
    TextProvider,
    VisionProvider,
)
from kdp_studio.providers.registry import (
    create_image_provider,
    create_text_provider,
    create_vision_provider,
)
from kdp_studio.services.aplus import AplusRequest, AplusResult, aplus_book, aplus_plan
from kdp_studio.services.common import (
    book_session,
    check_book_file,
    check_log_level,
    concurrency,
    image_quality,
    open_book,
    read_config,
)
from kdp_studio.services.cover import (
    CoverRequest,
    CoverResult,
    CoverSetup,
    badge_problems,
    badge_text,
    cover_book,
    cover_geometry,
    cover_pages,
    cover_plan,
    cover_run,
    cover_setup,
    cover_texts,
    make_cover,
)
from kdp_studio.services.errors import (
    AppError,
    BookBusyError,
    BudgetExceededError,
    DataError,
    ProviderFailedError,
)
from kdp_studio.services.finalize import (
    FinalizeRequest,
    FinalizeResult,
    finalize_book,
    finalize_step,
)
from kdp_studio.services.fonts import check_font, check_glyphs, warn_glyphs
from kdp_studio.services.front_matter import (
    BelongsToRequest,
    FrontChoice,
    FrontMatterRequest,
    FrontMatterResult,
    belongs_to_blocker,
    belongs_to_book,
    belongs_to_plan,
    front_choice,
    front_matter_book,
    front_matter_plan,
    front_matter_step,
    remove_belongs_to,
)
from kdp_studio.services.front_matter import first_page as page_one_of
from kdp_studio.services.ideas import RedoIdeasRequest, redo_ideas, redo_ideas_plan
from kdp_studio.services.images import (
    ImagesRequest,
    ImagesResult,
    images_book,
    images_plan,
    images_step,
)
from kdp_studio.services.market_copy import MarketCopyRequest, market_copy, market_copy_plan
from kdp_studio.services.new_book import (
    NewBookRequest,
    book_spec,
    ideas_step,
    new_book,
    new_book_dir,
    new_book_plan,
)
from kdp_studio.services.pages import AddPagesRequest, add_pages, add_pages_plan
from kdp_studio.services.price import (
    MarketPrice,
    PriceRequest,
    PriceResult,
    parse_price,
    price_book,
)
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    RAISE_LIMIT,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    image_providers,
    save_limit,
    text_provider,
)
from kdp_studio.services.published import (
    PublishedRequest,
    UnpublishRequest,
    mark_published,
    unmark_published,
    warn_published,
)
from kdp_studio.ui.launch import UiArgs, run_ui
from kdp_studio.validation import (
    plural,
)


class ExitCode(IntEnum):
    """Kody wyjścia (spec §9.3)."""

    OK = 0
    VALIDATION_ERROR = 1
    PARTIAL = 2
    BUDGET_EXCEEDED = 3
    PROVIDER_ERROR = 4


# Jedyne miejsce, w którym wyjątki usług (D11) dostają kody wyjścia; używa go `main()`.
EXIT_CODES: dict[type[AppError], ExitCode] = {
    DataError: ExitCode.VALIDATION_ERROR,
    BookBusyError: ExitCode.VALIDATION_ERROR,
    BudgetExceededError: ExitCode.BUDGET_EXCEEDED,
    ProviderFailedError: ExitCode.PROVIDER_ERROR,
}

IMAGE_QUALITIES: tuple[str, ...] = get_args(ImageQuality)
STEP_LABELS = {
    "ideas": "pomysły",
    "redo": "nowe pomysły",
    "images": "grafiki",
    "finalize": "obróbka",
    "belongs-to": "strona „belongs to”",
    "front-matter": "strony wstępne",
    "cover": "okładka",
    "aplus": "A+ Content",
    "keywords": "słowa kluczowe",
    "market-copy": "kopia na inny rynek",
    "pages": "nowe strony",
}
COST_LABELS = {"ideas": "pomysły", "images": "grafiki", "qa": "QA", "aplus": "teksty A+"}

_log = logging.getLogger("kdp_studio.cli")

app = typer.Typer(
    name="kdp-studio",
    help="Generator kolorowanek pod Amazon KDP.",
    no_args_is_help=True,
    add_completion=False,
)


@app.callback()
def _root() -> None:
    """Generator kolorowanek pod Amazon KDP."""


def _fail(lines: Sequence[str], code: ExitCode = ExitCode.VALIDATION_ERROR) -> typer.Exit:
    _fail_lines(lines)
    return typer.Exit(code)


class ConsoleProgress:
    """Port `Progress` usług (D11) na konsoli: komunikaty na stdout, ostrzeżenia na stderr."""

    def step_started(self, step: str) -> None:
        pass  # początek kroku widać po jego komunikatach

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        line = f"Czas kroku ({STEP_LABELS[step]}): {format_duration(duration_s)}"
        if cost_usd is not None:
            line += f", koszt {format_usd(cost_usd)}"
        typer.echo(f"{line}.")

    def track(self, label: str, total: int) -> AbstractContextManager[Callable[[], None]]:
        return progress_bar(label, total)

    def info(self, message: str) -> None:
        typer.echo(message)

    def warning(self, message: str) -> None:
        typer.echo(f"Ostrzeżenie: {message}", err=True)


PROGRESS: Progress = ConsoleProgress()


class _PlanProgress(ConsoleProgress):
    """`--plan --json`: stdout to sam JSON planu, więc komunikaty idą na stderr."""

    def info(self, message: str) -> None:
        typer.echo(message, err=True)


def _plan_progress(as_json: bool) -> Progress:
    return _PlanProgress() if as_json else PROGRESS


def _warn(lines: Sequence[str]) -> None:
    warn(PROGRESS, lines)


def _fail_lines(lines: Sequence[str]) -> None:
    for line in lines:
        typer.echo(f"Błąd: {line}", err=True)
        log_event(_log, logging.ERROR, "error", message=line)


# --- Wspólne opcje ----------------------------------------------------------------------

ThemeOpt = Annotated[str | None, typer.Option(help="Tematyka lub roboczy tytuł kolorowanki.")]
AgeOpt = Annotated[str | None, typer.Option(help="Profil wieku z config/ages.yaml.")]
StyleOpt = Annotated[str | None, typer.Option(help="Profil stylu z config/styles.yaml.")]
FormatOpt = Annotated[
    str | None,
    typer.Option(
        "--format", help=f"Profil formatu z config/formats.yaml. Domyślnie {DEFAULT_FORMAT}."
    ),
]
ConfigFileOpt = Annotated[
    Path | None,
    typer.Option(
        "--config-file",
        help="Plik parametrów książki (YAML albo manifest.json innej książki, FR-20); "
        "flagi nadpisują jego wartości.",
    ),
]
MarketOpt = Annotated[
    str | None,
    typer.Option(
        help="Rynek Amazona z config/markets.yaml (FR-19): odmiana języka metadanych, napisy "
        "programu i ceny. Domyślnie default_market z settings.yaml."
    ),
]
PagesOpt = Annotated[
    int | None, typer.Option(help="Liczba grafik (stron kolorowanki), 1–200. Domyślnie 30.")
]
ScenesOpt = Annotated[
    Path | None,
    typer.Option(
        "--scenes",
        help="Plik YAML z listą własnych scen (title, scene, opcjonalnie elements, FR-26), "
        "po jednej na stronę; model ich nie wymyśla, tylko tłumaczy, a sam dopisuje zapas "
        "dla QA. Liczba stron to liczba scen.",
    ),
]
CharacterOpt = Annotated[
    list[str] | None,
    typer.Option(
        "--character",
        help="Bohater obecny na większości stron (FR-27): sam wygląd po angielsku albo @plik "
        "z polami look, name i personality (YAML albo tekst z nagłówkami # Look, # Name, "
        f"# Personality). Można powtórzyć, najwyżej {MAX_CHARACTERS} bohaterów. Imię i charakter "
        "nie trafiają do promptów obrazu.",
    ),
]
StrictOpt = Annotated[
    bool | None,
    typer.Option("--strict/--no-strict", help="Za mało stron dla KDP to błąd, nie ostrzeżenie."),
]
OutputDirOpt = Annotated[
    Path | None,
    typer.Option(help="Katalog, w którym powstaje katalog książki. Domyślnie output."),
]
ReviewOpt = Annotated[
    bool | None,
    typer.Option(
        "--review-ideas/--no-review-ideas",
        help="Weryfikacja pomysłów przed grafikami (FR-03a). Domyślnie z settings.yaml.",
    ),
]
ConcurrencyOpt = Annotated[
    int | None,
    typer.Option(
        help=f"Grafiki generowane równolegle, 1–{MAX_CONCURRENCY}. Domyślnie z settings.yaml."
    ),
]
ImageProviderOpt = Annotated[
    str | None, typer.Option(help="Dostawca grafik z rejestru. Domyślnie z settings.yaml.")
]
QualityOpt = Annotated[
    str | None,
    typer.Option(
        "--image-quality",
        help=f"Jakość modelu obrazu: {', '.join(IMAGE_QUALITIES)}. Domyślnie z settings.yaml.",
    ),
]
QaOpt = Annotated[
    bool | None,
    typer.Option(
        "--qa/--no-qa",
        help="Kontrola jakości stron modelem z wizją; odrzucone strony są generowane "
        "ponownie z zapasowych pomysłów (FR-07). Domyślnie z settings.yaml.",
    ),
]
GenerateCoverOpt = Annotated[
    bool | None,
    typer.Option(
        "--cover/--no-cover",
        help="Okładka (FR-15) jako ostatni krok, gdy wszystkie strony są gotowe: strony wybiera "
        "model z wizją, reszta ustawień z settings.yaml (cover). Liczy się do --max-cost. "
        "Domyślnie cover.in_generate.",
    ),
]
SpineBandOpt = Annotated[
    bool | None,
    typer.Option(
        "--spine-band/--no-spine-band",
        help="Gdy żadna próba tyłu okładki nie przejdzie kontroli styku z przodem, zakryj "
        "grzbiet jednolitym pasem w kolorze z przodu zamiast wygładzać przejście. Działa przy "
        "kolorowej okładce. Domyślnie cover.spine_band.enabled.",
    ),
]
TitleColorOpt = Annotated[
    str | None,
    typer.Option(
        "--title-color",
        help="Kolor tytułu na przodzie: palette (kolor z pokolorowanej grafiki, nasycony i inny "
        "niż tło za tytułem), config (cover.title_fill_rgb i subtitle_fill_rgb) albo kolor "
        f"({COLOR_HELP}), np. jeden z palety przodu, którą wypisuje polecenie cover. Domyślnie "
        "cover.title_color.",
    ),
]
TitleHaloOpt = Annotated[
    bool | None,
    typer.Option(
        "--title-halo/--no-title-halo",
        help="Biała otoczka wokół czarnego obrysu liter tytułu (szerokość cover.title_halo_pt): "
        "odcina tytuł od ruchliwej grafiki pod nim. Domyślnie cover.title_halo.",
    ),
]
TitleStyleOpt = Annotated[
    str | None,
    typer.Option(
        "--title-style",
        help="Wyróżnienie frazy rodzaju książki („Coloring Book”) w tytule na przodzie: ribbon "
        "(wstążka), band (pasek), color (linia w innym kolorze) albo none. Kolejność słów zostaje "
        "jak w metadanych. Domyślnie cover.title_layout.type_style.",
    ),
]
TaglineOpt = Annotated[
    str | None,
    typer.Option(
        "--tagline",
        help='Hasło po łuku nad dolną krawędzią przodu, np. "An ABC Adventure" ("" bez hasła). '
        "To tekst spoza tytułu, który KDP może zakwestionować. Domyślnie cover.tagline.",
    ),
]
BadgeCornerOpt = Annotated[
    str | None,
    typer.Option(
        "--badge-corner",
        help="Róg przodu na plakietkę z wiekiem (FR-31): auto, top_right, bottom_right, "
        "bottom_left albo top_left, gdy wybór programu zasłania postać. auto (domyślnie): róg "
        "z najspokojniejszą grafiką spośród cover.age_badge.corners.",
    ),
]
BadgeFillOpt = Annotated[
    str | None,
    typer.Option(
        "--badge-fill",
        help="Wypełnienie plakietki z wiekiem (FR-31): auto (kolor z palety przodu) albo kolor "
        f"({COLOR_HELP}), który wygrywa z paletą. Domyślnie cover.age_badge.fill.",
    ),
]
BadgeTextOpt = Annotated[
    str | None,
    typer.Option(
        "--badge-text",
        help=f"Kolor napisu plakietki z wiekiem ({COLOR_HELP}). Domyślnie "
        "cover.age_badge.text_rgb.",
    ),
]
SubtitleModeOpt = Annotated[
    str | None,
    typer.Option(
        "--subtitle-mode",
        help="Podtytuł na przodzie (FR-31): auto (plakietka z wiekiem, gdy podtytuł jest "
        "nieczytelny w miniaturze), text (podtytuł), badge (plakietka zamiast podtytułu), "
        "badge_small_subtitle (plakietka i mały podtytuł na dole) albo none (sam tytuł, "
        "do trzech linii). Domyślnie cover.subtitle.",
    ),
]
BadgeLabelOpt = Annotated[
    str | None,
    typer.Option(
        "--badge-label",
        help="Napis plakietki z wiekiem: ages („AGES 6-8”) albo kids („FOR KIDS 6-8”), "
        "w języku rynku (terms.age_badge). Domyślnie cover.age_badge.label.",
    ),
]
BadgeShapeOpt = Annotated[
    str | None,
    typer.Option(
        "--badge-shape",
        help="Kształt plakietki: auto (z motywu książki), cloud, starburst, circle, snowflake, "
        "heart, egg albo splat. Domyślnie cover.age_badge.shape.",
    ),
]
BookArg = Annotated[Path, typer.Argument(help="Katalog książki (z kroku kdp-studio ideas).")]
SidedOpt = Annotated[
    bool | None,
    typer.Option(
        "--single-sided/--double-sided",
        help="Druk jednostronny (każda grafika z pustym tyłem, D8) albo dwustronny (FR-22). "
        "Domyślnie interior.single_sided z settings.yaml; w finalize: wartość książki.",
    ),
]
BelongsToOpt = Annotated[
    bool | None,
    typer.Option(
        "--belongs-to-page/--no-belongs-to-page",
        help="Skrót: strona 1 to „This book belongs to…” (FR-14) albo, z --no-belongs-to-page, "
        "strona tytułowa do kolorowania (--first-page title).",
    ),
]
FirstPageOpt = Annotated[
    str | None,
    typer.Option(
        "--first-page",
        help="Strona 1 (FR-23): title (tytułowa do kolorowania) albo belongs-to (FR-14). "
        "Domyślnie front_matter.first_page z settings.yaml.",
    ),
]
InstructionsOpt = Annotated[
    bool | None,
    typer.Option(
        "--instructions/--no-instructions",
        help="Strona z instrukcją i pusta strona za nią (FR-23): 4 strony wstępne zamiast 2. "
        "Domyślnie front_matter.instructions z settings.yaml.",
    ),
]
CopyrightOpt = Annotated[
    str | None,
    typer.Option(
        "--copyright",
        help="Tekst praw autorskich (FR-23): minimal, short albo full. Domyślnie "
        "front_matter.copyright z settings.yaml.",
    ),
]
CopyrightOwnerOpt = Annotated[
    str | None,
    typer.Option(
        "--copyright-owner",
        help="Właściciel praw autorskich na stronie praw (FR-23): pseudonim, imię i nazwisko "
        "albo firma. Domyślnie publisher.copyright_owner z settings.yaml.",
    ),
]
GenerateFrontOpt = Annotated[
    bool | None,
    typer.Option(
        "--front-matter/--no-front-matter",
        help="Strony wstępne z modelem obrazu (strona 1, ilustracja instrukcji) przed finalize, "
        "jak kdp-studio front-matter. Bez nich finalize robi stronę 1 z samym tytułem. "
        "Domyślnie front_matter.in_generate z settings.yaml.",
    ),
]
MaxCostOpt = Annotated[
    float | None,
    typer.Option(
        help="Limit kosztu API całej książki w USD (FR-10), razem z wcześniejszymi "
        "uruchomieniami (cost_usd w manifeście); po przekroczeniu nowe grafiki nie startują, "
        "a program kończy się kodem 3. Nowa książka: domyślnie z settings.yaml; przy kroku "
        "istniejącej zostaje jej nowym limitem (bez flagi: limit z manifestu).",
    ),
]
LogLevelOpt = Annotated[
    str | None,
    typer.Option(
        help=f"Poziom logu kdp-studio.log w katalogu książki: {', '.join(LOG_LEVELS)} "
        "(debug zapisuje też każde wywołanie API). Domyślnie z settings.yaml.",
    ),
]
PlanOpt = Annotated[
    bool,
    typer.Option(
        "--plan",
        help="Tylko plan: co krok zrobi i szacowany koszt (bez ponowień i z ponowieniami QA), "
        "bez wywołań API i bez zmian w plikach książki.",
    ),
]
JsonOpt = Annotated[
    bool,
    typer.Option("--json", help="Z --plan: plan jako JSON na stdout (do odczytu przez UI)."),
]


def _cli_input(**values: Any) -> BookInput:
    """Wartości flag (None: nie podano), bez walidacji: sprawdzają je polecenia."""
    return BookInput.model_construct(**values)


def _cli_section(**values: Any) -> SectionInput:
    return SectionInput.model_construct(**values)


def _cli_cover(**values: Any) -> CoverInput:
    return CoverInput.model_construct(**values)


def _cli_aplus(**values: Any) -> AplusBookInput:
    return AplusBookInput.model_construct(**values)


def _load_file(path: Path | None) -> LoadedFile | None:
    if path is None:
        return None
    try:
        return load_book_file(path)
    except BookInputError as e:
        raise _fail(e.errors) from e


def _scenes_file(path: Path | None) -> list[UserScene] | None:
    if path is None:
        return None
    try:
        return load_scenes(path)
    except BookInputError as e:
        raise _fail(e.errors) from e


def _characters(values: list[str] | None) -> list[Character] | None:
    if not values:
        return None
    try:
        return parse_character_flags(values)
    except BookInputError as e:
        raise _fail(e.errors) from e


def _resolve(
    config: AppConfig,
    config_file: Path | None,
    cli: BookInput,
    names: dict[str, str] | None = None,
) -> Resolved:
    """Flagi, plik parametrów i settings.yaml w jedną skuteczną wartość każdego klucza (FR-20)."""
    resolved = resolve_input(cli, _load_file(config_file), config, names)
    if resolved.file is not None:
        typer.echo(f"Plik parametrów książki: {resolved.file.path}")
    return resolved


def _service[T](call: Callable[[], T]) -> T:
    """Wywołanie usługi (D11) w miejscu, gdzie CLI czeka na `typer.Exit` (np. `_step_cover`)."""
    try:
        return call()
    except AppError as e:
        raise _fail(e.errors, EXIT_CODES[type(e)]) from e


def _factory() -> ProviderFactory:
    """Dostawcy z funkcji modułu `cli` w chwili wywołania: testy CLI je podmieniają."""
    return ProviderFactory(create_text_provider, create_image_provider, create_vision_provider)


def _check_book_file(resolved: Resolved, manifest: Manifest) -> None:
    _service(lambda: check_book_file(resolved, manifest))


def _workers(config: AppConfig, value: int | None) -> int:
    return _service(lambda: concurrency(config, value))


def _quality(config: AppConfig, quality: str | None) -> str:
    return _service(lambda: image_quality(config, quality))


def _cost_limit(config: AppConfig, max_cost: float | None, models: Sequence[str]) -> float:
    return _service(lambda: cost_limit(config, max_cost, models))


def _cost_tracker(
    config: AppConfig, max_cost: float | None, models: list[str], spent_before: float = 0.0
) -> CostTracker:
    """Limit budżetu książki (FR-10); kod 3, gdy książka już wydała limit."""
    return _service(lambda: cost_tracker(config, max_cost, models, spent_before))


# --- Plan kosztu bez wywołań API (#90) ---------------------------------------------------------


def _plan_wanted(plan: bool, as_json: bool) -> bool:
    if as_json and not plan:
        raise _fail(["--json działa tylko z --plan"])
    return plan


@dataclass
class _Planner:
    """Limit książki i szacunek kosztu do `--plan`; ceny modeli sprawdzone jak przed krokiem."""

    config: AppConfig
    step: str
    book: Path
    limit: float
    estimator: Estimator

    def calls(self, quality: str, qa: bool) -> ImageCalls:
        models = self.config.settings.models
        return ImageCalls(self.estimator, models.image, quality, models.vision if qa else None)

    def show(
        self, manifest: Manifest, items: Sequence[PlanItem], notes: Sequence[str], as_json: bool
    ) -> NoReturn:
        step_plan = StepPlan(
            step=self.step,
            book=str(self.book),
            items=list(items),
            notes=list(notes),
            book_cost_usd=manifest.cost_usd,
            limit_usd=self.limit,
        )
        if as_json:
            typer.echo(step_plan.model_dump_json(indent=2))
        else:
            _print_plan(step_plan)
        raise typer.Exit(ExitCode.OK)


def _planner(
    config: AppConfig, step: str, book: Path, max_cost: float | None, models: Sequence[str | None]
) -> _Planner:
    settings = config.settings
    limit = _cost_limit(config, max_cost, [m for m in models if m is not None])
    return _Planner(
        config, step, book, limit, Estimator(settings.api_pricing, settings.cost_estimate)
    )


def _calls_text(calls: Sequence[PlannedCall]) -> str:
    parts = []
    for call in calls:
        text = f"{CALL_LABELS[call.kind]} {call.count}"
        if call.max_count != call.count:
            text += f" (do {call.max_count})"
        parts.append(text)
    return ", ".join(parts)


def _cost_range(cost: float, top: float) -> str:
    return format_usd(cost) if top == cost else f"{format_usd(cost)} (do {format_usd(top)})"


def _print_plan(plan: StepPlan) -> None:
    typer.echo(f"Plan kroku {plan.step} (bez wywołań API, książka bez zmian): {plan.book}")
    for item in plan.items:
        typer.echo(
            f"  {item.name}: {item.reason}; {_calls_text(item.calls)}; "
            f"{_cost_range(item.cost_usd, item.max_cost_usd)}"
        )
    for note in plan.notes:
        typer.echo(f"  {note}")
    if not plan.api_calls:
        typer.echo("Bez wywołań API: krok nic nie kosztuje.")
        return
    totals = total_calls(plan.items)
    models: dict[CallKind, str] = {}
    for item in plan.items:
        for call in item.calls:
            label = call.model if call.quality is None else f"{call.model}, jakość {call.quality}"
            models.setdefault(call.kind, label)
    typer.echo(
        "Wywołania: "
        + "; ".join(
            f"{CALL_LABELS[kind]} {count}"
            + (f" (do {top})" if top != count else "")
            + f", {models[kind]}"
            for kind, (count, top) in totals.items()
        )
        + "."
    )
    typer.echo(
        f"Szacowany koszt: {format_usd(plan.cost_usd)} bez ponowień, najwyżej "
        f"{format_usd(plan.max_cost_usd)} z ponowieniami QA."
    )
    spent = plan.book_cost_usd
    after = _cost_range(spent + plan.cost_usd, spent + plan.max_cost_usd)
    typer.echo(
        f"Limit kosztu książki: {format_usd(plan.limit_usd)} (wydano dotąd "
        f"{format_usd(spent)}); po kroku {after}."
    )
    if plan.limit_reached:
        _warn([f"książka wydała już limit: krok nie wystartuje (kod 3); {RAISE_LIMIT}"])
    elif not plan.max_within_limit:
        _warn(["górna granica przekracza limit: krok może stanąć na limicie (kod 3)"])


def _show_plan(step_plan: StepPlan, as_json: bool) -> NoReturn:
    """Plan z usługi (#90) na stdout, tekstem albo jako JSON (`--json`), i kod 0."""
    if as_json:
        typer.echo(step_plan.model_dump_json(indent=2))
    else:
        _print_plan(step_plan)
    raise typer.Exit(ExitCode.OK)


def _text_provider(config: AppConfig) -> TextProvider:
    return _service(lambda: text_provider(config, _factory()))


def _image_providers(
    config: AppConfig, fmt: str, image_provider: str | None, need_vision: bool
) -> tuple[ImageProvider, VisionProvider | None]:
    """Dostawcy kroku 2 (i okładki w generate), tworzeni przed pierwszym wywołaniem API."""
    return _service(lambda: image_providers(config, fmt, image_provider, need_vision, _factory()))


# --- Krok 1: pomysły ---------------------------------------------------------------------


@app.command()
def ideas(
    book: Annotated[
        Path | None,
        typer.Argument(help="Katalog istniejącej książki; tylko z --redo."),
    ] = None,
    config_file: ConfigFileOpt = None,
    theme: ThemeOpt = None,
    age: AgeOpt = None,
    style: StyleOpt = None,
    format_: FormatOpt = None,
    market: MarketOpt = None,
    pages: PagesOpt = None,
    scenes: ScenesOpt = None,
    character: CharacterOpt = None,
    strict: StrictOpt = None,
    output_dir: OutputDirOpt = None,
    review_ideas: ReviewOpt = None,
    redo: Annotated[
        str | None,
        typer.Option(
            help="Id pomysłów do zastąpienia nowymi, po przecinku (np. idea_07,idea_19); "
            "wymaga katalogu książki."
        ),
    ] = None,
    copyright_: CopyrightOpt = None,
    copyright_owner: CopyrightOwnerOpt = None,
    instructions: InstructionsOpt = None,
    single_sided: SidedOpt = None,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Krok 1: pomysły, prompty i manifest, bez grafik (FR-17). Tani podgląd książki."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    if book is not None:
        if config_file is not None:
            raise _fail(["--redo działa na istniejącej książce: nie podawaj --config-file"])
        if redo is None:
            raise _fail(["z katalogiem książki podaj --redo idea_XX,…"])
        if theme is not None or age is not None or style is not None:
            raise _fail(["--redo działa na istniejącej książce: nie podawaj --theme/--age/--style"])
        if scenes is not None:
            raise _fail(["--redo działa na istniejącej książce: nie podawaj --scenes"])
        if character:
            raise _fail(["--redo: bohaterowie książki są w manifeście, nie podawaj --character"])
        if market is not None:
            raise _fail(["--redo: rynek książki jest w manifeście, nie podawaj --market"])
        if single_sided is not None:
            raise _fail(["--redo: tryb druku zmienia kdp-studio finalize --single-sided/…"])
        if copyright_ is not None or copyright_owner is not None or instructions is not None:
            raise _fail(
                ["--redo: strony wstępne zmienia kdp-studio front-matter, nie --copyright itp."]
            )
        request = RedoIdeasRequest(
            book=book,
            ids=_redo_list("--redo", redo, "id pomysłów, np. idea_07,idea_19"),
            values=_cli_input(review_ideas=review_ideas, max_cost=max_cost, log_level=log_level),
        )
        if planned:
            _show_plan(redo_ideas_plan(config, request), as_json)
        redo_ideas(config, request, PROGRESS, _factory())
        return
    if redo is not None:
        raise _fail(["--redo wymaga katalogu książki: kdp-studio ideas <katalog> --redo …"])

    new_request = NewBookRequest(
        values=_cli_input(
            theme=theme,
            age=age,
            style=style,
            format=format_,
            pages=pages,
            scenes=_scenes_file(scenes),
            characters=_characters(character),
            market=market,
            strict=strict,
            output_dir=None if output_dir is None else str(output_dir),
            review_ideas=review_ideas,
            copyright=copyright_,
            copyright_owner=copyright_owner,
            instructions=instructions,
            single_sided=single_sided,
            max_cost=max_cost,
            log_level=log_level,
        ),
        config_file=config_file,
    )
    if planned:
        _show_plan(new_book_plan(config, new_request, _plan_progress(as_json)), as_json)
    result = new_book(config, new_request, PROGRESS, _factory())
    target = result.book
    typer.echo(f"Przejrzyj {target / IDEAS_FILE}, a potem: kdp-studio images {target}")


# --- Krok 2: surowe grafiki ----------------------------------------------------------------


def _redo_list(option: str, value: str, example: str) -> list[str]:
    """Pozycje opcji z listą po przecinku, bez powtórzeń; pusta lista to błąd (kod 1)."""
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise _fail([f"{option}: podaj {example}"])
    return list(dict.fromkeys(items))


@app.command()
def images(
    book: BookArg,
    config_file: ConfigFileOpt = None,
    redo: Annotated[
        str | None,
        typer.Option(
            help="Strony z nową grafiką z tego samego pomysłu, po przecinku (np. "
            "page_07,page_12 albo 7,12). Nowa grafika zastępuje plik w raw/, także własną "
            "poprawioną wersję."
        ),
    ] = None,
    concurrency: ConcurrencyOpt = None,
    image_provider: ImageProviderOpt = None,
    image_quality: QualityOpt = None,
    qa: QaOpt = None,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Krok 2: surowe grafiki stron, których brakuje albo trzeba je odnowić (FR-17)."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    request = ImagesRequest(
        book=book,
        redo=[] if redo is None else _redo_list("--redo", redo, "strony, np. page_07,page_12"),
        values=_cli_input(
            concurrency=concurrency,
            image_provider=image_provider,
            image_quality=image_quality,
            qa=qa,
            max_cost=max_cost,
            log_level=log_level,
        ),
        config_file=config_file,
    )
    if planned:
        _show_plan(images_plan(config, request), as_json)
    result = images_book(config, request, PROGRESS, _factory())
    if not result.complete:
        raise typer.Exit(ExitCode.PARTIAL)
    if open_book(book).manifest.status != "completed":
        typer.echo(f"Przejrzyj {book / RAW_DIR}, a potem: kdp-studio finalize {book}")


# --- Krok 3: gotowe strony -------------------------------------------------------------------


def _finalize_code(result: FinalizeResult) -> ExitCode:
    return ExitCode.OK if result.complete else ExitCode.PARTIAL


@app.command()
def finalize(
    book: BookArg,
    single_sided: SidedOpt = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Opublikowana książka (FR-28): zmień tryb druku mimo blokady; zmienia liczbę "
            "stron, grzbiet i okładkę.",
        ),
    ] = False,
    log_level: LogLevelOpt = None,
) -> None:
    """Krok 3: gotowe strony, wektory, interior.pdf i canva.md, bez wywołań API (FR-17, FR-22)."""
    request = FinalizeRequest(
        book=book, force=force, values=_cli_input(single_sided=single_sided, log_level=log_level)
    )
    raise typer.Exit(_finalize_code(finalize_book(read_config(), request, PROGRESS)))


# --- Strona „This book belongs to…” (FR-14) ----------------------------------------------------


@app.command("belongs-to")
def belongs_to(
    book: Annotated[Path, typer.Argument(help="Katalog książki po kroku kdp-studio images.")],
    config_file: ConfigFileOpt = None,
    image_quality: QualityOpt = None,
    qa: QaOpt = None,
    remove: Annotated[
        bool,
        typer.Option(
            "--remove",
            help=f"Usuwa stronę z książki: {FRONT_NAME}.png i wpis w manifeście (surowa "
            "grafika zostaje).",
        ),
    ] = False,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Strona „This book belongs to…” w motywie książki (FR-14): ramka z modelu obrazu, napis
    i miejsce na imię wpisuje program. Po kroku images; po finalize odświeża też canva.md."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    request = BelongsToRequest(
        book=book,
        values=_cli_input(
            log_level=log_level,
            belongs_to=_cli_section(qa=qa, image_quality=image_quality, max_cost=max_cost),
        ),
        config_file=config_file,
    )
    if remove:
        if image_quality is not None or qa is not None or max_cost is not None or planned:
            raise _fail(["--remove nie łączy się z --image-quality, --qa, --max-cost ani --plan"])
        remove_belongs_to(config, request, PROGRESS)
        return
    if planned:
        _show_plan(belongs_to_plan(config, request), as_json)
    raise typer.Exit(_front_code(belongs_to_book(config, request, PROGRESS, _factory())))


def _front_code(result: FrontMatterResult) -> ExitCode:
    return ExitCode.OK if result.complete else ExitCode.PARTIAL


@app.command("front-matter")
def front_matter_cmd(
    book: Annotated[Path, typer.Argument(help="Katalog książki po kroku kdp-studio images.")],
    config_file: ConfigFileOpt = None,
    first_page: FirstPageOpt = None,
    instructions: InstructionsOpt = None,
    copyright_: CopyrightOpt = None,
    copyright_owner: CopyrightOwnerOpt = None,
    image_quality: QualityOpt = None,
    qa: QaOpt = None,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
    redo: Annotated[
        bool,
        typer.Option(
            "--redo",
            help="Nowe grafiki stron wstępnych z modelem, także aktualnych (jak action: "
            "regenerate w manifeście).",
        ),
    ] = False,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Strony wstępne z modelem obrazu (FR-23): strona 1 (tytułowa do kolorowania albo
    „This book belongs to…”) i ilustracja instrukcji. Prawa autorskie wpisuje finalize."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    request = FrontMatterRequest(
        book=book,
        redo=redo,
        values=_cli_input(
            first_page=first_page,
            instructions=instructions,
            copyright=copyright_,
            copyright_owner=copyright_owner,
            log_level=log_level,
            front_matter=_cli_section(qa=qa, image_quality=image_quality, max_cost=max_cost),
        ),
        config_file=config_file,
    )
    if planned:
        _show_plan(front_matter_plan(config, request), as_json)
    raise typer.Exit(_front_code(front_matter_book(config, request, PROGRESS, _factory())))


# --- Wszystkie kroki -----------------------------------------------------------------------


@app.command()
def generate(
    config_file: ConfigFileOpt = None,
    theme: ThemeOpt = None,
    age: AgeOpt = None,
    style: StyleOpt = None,
    format_: FormatOpt = None,
    market: MarketOpt = None,
    pages: PagesOpt = None,
    scenes: ScenesOpt = None,
    character: CharacterOpt = None,
    strict: StrictOpt = None,
    output_dir: OutputDirOpt = None,
    concurrency: ConcurrencyOpt = None,
    image_provider: ImageProviderOpt = None,
    image_quality: QualityOpt = None,
    review_ideas: ReviewOpt = None,
    qa: QaOpt = None,
    front_matter: GenerateFrontOpt = None,
    first_page: FirstPageOpt = None,
    belongs_to_page: BelongsToOpt = None,
    instructions: InstructionsOpt = None,
    copyright_: CopyrightOpt = None,
    copyright_owner: CopyrightOwnerOpt = None,
    single_sided: SidedOpt = None,
    cover_: GenerateCoverOpt = None,
    spine_band: SpineBandOpt = None,
    subtitle_mode: SubtitleModeOpt = None,
    badge_label: BadgeLabelOpt = None,
    badge_shape: BadgeShapeOpt = None,
    badge_corner: BadgeCornerOpt = None,
    title_color: TitleColorOpt = None,
    title_halo: TitleHaloOpt = None,
    title_style: TitleStyleOpt = None,
    tagline: TaglineOpt = None,
    badge_fill: BadgeFillOpt = None,
    badge_text: BadgeTextOpt = None,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
) -> None:
    """Generuje kolorowankę: kroki ideas, images i finalize po kolei (FR-17), opcjonalnie
    stronę „This book belongs to…” przed finalize (FR-14) i okładkę na końcu (FR-15)."""
    timer = StepTimer()
    config = read_config()
    resolved = _resolve(
        config,
        config_file,
        _cli_input(
            theme=theme,
            age=age,
            style=style,
            format=format_,
            pages=pages,
            scenes=_scenes_file(scenes),
            characters=_characters(character),
            market=market,
            strict=strict,
            output_dir=None if output_dir is None else str(output_dir),
            concurrency=concurrency,
            image_provider=image_provider,
            image_quality=image_quality,
            review_ideas=review_ideas,
            qa=qa,
            first_page=first_page,
            instructions=instructions,
            copyright=copyright_,
            copyright_owner=copyright_owner,
            single_sided=single_sided,
            max_cost=max_cost,
            log_level=log_level,
            front_matter=_cli_section(enabled=front_matter),
            belongs_to=_cli_section(enabled=belongs_to_page),
            cover=_cli_cover(
                enabled=cover_,
                spine_band=spine_band,
                subtitle_mode=subtitle_mode,
                badge_label=badge_label,
                badge_shape=badge_shape,
                badge_corner=badge_corner,
                title_color=title_color,
                title_halo=title_halo,
                title_style=title_style,
                tagline=tagline,
                badge_fill=badge_fill,
                badge_text=badge_text,
            ),
        ),
        GENERATE_FLAGS,
    )
    inp = resolved.input
    level = check_log_level(config, inp.log_level)
    spec = _service(lambda: book_spec(config, resolved, PROGRESS))
    config = config.for_market(spec.market)  # napis FR-14 i czcionki napisów rynku (FR-19)
    front_in = inp.front_matter or SectionInput()
    belongs_in = inp.belongs_to or SectionInput()
    cover_in = inp.cover or CoverInput()
    page_one = _service(lambda: page_one_of(config, inp.first_page, belongs_in.enabled))
    front = _service(
        lambda: front_choice(
            config, spec.market, inp.copyright, inp.copyright_owner, inp.instructions, page_one
        )
    )
    explicit = resolved.given("first_page") or resolved.given("belongs_to.enabled")
    do_front = bool(front_in.enabled) or explicit
    workers = _workers(config, inp.concurrency)
    quality = _quality(config, inp.image_quality)
    target = _service(lambda: new_book_dir(Path(inp.output_dir or DEFAULT_OUTPUT_DIR), spec))
    do_qa = bool(inp.qa)
    do_review = bool(inp.review_ideas)
    do_cover = bool(cover_in.enabled)
    if spine_band and not do_cover:
        _warn(["--spine-band działa tylko z okładką (--cover)"])
    cover_setup = _generate_cover_setup(config, spec, cover_in) if do_cover else None
    if do_front and page_one == "belongs-to":
        _service(lambda: check_font(config))
        _service(lambda: check_glyphs(config, spec.market, "belongs_to"))
    if not do_cover:
        warn_glyphs(config, spec.market, PROGRESS)
    # Wszyscy dostawcy przed pierwszym wywołaniem API: zły klucz albo proporcja wychodzą od razu.
    provider = _text_provider(config)
    need_vision = do_qa or (cover_setup is not None and cover_setup.needs_vision)
    images_provider, vision = _image_providers(config, spec.format, inp.image_provider, need_vision)
    costs = _cost_tracker(config, inp.max_cost, [provider.model, *_models(images_provider, vision)])

    with book_session(target, level):
        log_event(_log, logging.INFO, "run_start", command="generate", book=str(target))
        with run_step(PROGRESS, timer, "ideas", costs):
            ideas_step(config, spec, target, provider, do_review, costs, front, resolved, PROGRESS)
        if costs.over_budget():
            code = _stop_after_ideas(target, costs)
        else:
            with run_step(PROGRESS, timer, "images", costs):
                code = _step_code(
                    images_step(
                        config,
                        target,
                        images_provider,
                        vision if do_qa else None,
                        workers,
                        quality,
                        costs,
                        PROGRESS,
                    )
                )
        if do_front and code not in (ExitCode.PROVIDER_ERROR, ExitCode.BUDGET_EXCEEDED):
            code = max(
                code,
                _generate_front_matter(
                    config,
                    target,
                    images_provider,
                    vision if do_qa else None,
                    quality,
                    costs,
                    timer,
                    front,
                ),
            )
        # Po błędzie krytycznym albo przekroczonym limicie krok 3 czeka na dokończenie kroku 2.
        if code not in (ExitCode.PROVIDER_ERROR, ExitCode.BUDGET_EXCEEDED):
            with run_step(PROGRESS, timer, "finalize"):
                result = finalize_step(config, target, None, PROGRESS)
                code = max(code, _finalize_code(result))
        if cover_setup is not None:
            cover_code = _step_cover(
                config, target, cover_setup, images_provider, vision, costs, timer
            )
            code = code if cover_code is None else max(code, cover_code)
        _report_summary(target, timer, costs, ExitCode(code))
    raise typer.Exit(code)


def _generate_front_matter(
    config: AppConfig,
    target: Path,
    images: ImageProvider,
    vision: VisionProvider | None,
    quality: str,
    costs: CostTracker,
    timer: StepTimer,
    front: FrontChoice,
) -> ExitCode:
    """Krok `generate` między images a finalize (FR-23); canva.md pisze finalize."""
    blocker = belongs_to_blocker(target, open_book(target).manifest)
    if blocker is not None:
        _warn([f"strony wstępne z modelem pominięte: {blocker}"])
        return ExitCode.PARTIAL
    with run_step(PROGRESS, timer, "front-matter", costs):
        result = front_matter_step(
            config, target, images, vision, quality, costs, PROGRESS, choice=front, refresh=False
        )
    return _step_code(result)


GENERATE_FLAGS = {
    "front_matter.enabled": "--front-matter",
    "belongs_to.enabled": "--belongs-to-page",
    "cover.enabled": "--cover",
}


def _generate_cover_setup(config: AppConfig, spec: BookSpec, cover: CoverInput) -> CoverSetup:
    """`generate --cover`: kontrole okładki przed pierwszym wywołaniem API. Strony wybiera
    model z wizją (cover.select_pages), więc nie ma tu --cover-page ani --thumbnails."""
    count = config.settings.cover.thumbnails
    _service(lambda: check_glyphs(config, spec.market, "cover"))
    if spec.pages <= count:
        raise _fail(
            [f"--cover: okładka potrzebuje co najmniej {count + 1} stron (przód i miniatury)"]
        )
    setup = _service(
        lambda: cover_setup(
            config,
            cover.color,
            cover.select_pages,
            cover.qa,
            cover.back_text,
            cover.spine_band,
            _quality(config, cover.image_quality),
            _converter,
            title_color=cover.title_color,
            subtitle_mode=cover.subtitle_mode,
            badge_label=cover.badge_label,
            badge_shape=cover.badge_shape,
            badge_corner=cover.badge_corner,
            title_halo=cover.title_halo,
            title_style=cover.title_style,
            tagline=cover.tagline,
            badge_fill=cover.badge_fill,
            badge_text=cover.badge_text,
        )
    )
    problems = badge_problems(config, spec.market, spec.age, setup.subtitle_mode)
    if problems:
        raise _fail(problems)
    texts = badge_text(config, spec, setup) + "\n" + (setup.tagline or "")
    _service(lambda: check_glyphs(config, spec.market, "cover", texts))
    return setup


def _step_cover(
    config: AppConfig,
    target: Path,
    setup: CoverSetup,
    images: ImageProvider,
    vision: VisionProvider | None,
    costs: CostTracker,
    timer: StepTimer,
) -> ExitCode | None:
    """Ostatni krok `generate --cover`. Tylko gdy wszystkie strony są `ok`; inaczej pominięty
    z komunikatem (None: kod wyjścia zostaje z poprzednich kroków)."""
    writer = open_book(target)
    manifest = writer.manifest
    missing = [p.name for p in manifest.pages if p.status != "ok"]
    if missing:
        shown = ", ".join(missing[:5]) + (", …" if len(missing) > 5 else "")
        _warn(
            [
                f"okładka pominięta: nie wszystkie strony są gotowe ({shown})",
                f"po dokończeniu książki: kdp-studio cover {target}",
            ]
        )
        return None
    try:
        # Tytuł książki jest znany dopiero po pomysłach: znaki czcionki tytułu tu, przed API.
        texts = cover_texts(target, setup.back_text) + "\n" + (setup.tagline or "")
        check_glyphs(config, manifest.input.market, "cover", texts)
        pick = cover_pages(target, manifest, None, None, config.settings.cover.thumbnails)
        run = cover_run(
            target,
            writer,
            config,
            cover_geometry(config, manifest),
            setup,
            pick,
            images if setup.color else None,
            vision if setup.needs_vision else None,
            costs,
            PROGRESS,
        )
        with run_step(PROGRESS, timer, "cover", costs):
            return _cover_code(make_cover(run))
    except AppError as e:  # podsumowanie generate i tak powstaje
        _fail_lines(e.errors)
        return EXIT_CODES[type(e)]


def _step_code(result: ImagesResult | FrontMatterResult) -> ExitCode:
    """Kod wyjścia kroku z wynikiem usługi, który nie rzuca wyjątku (generate)."""
    if result.errors:
        _fail_lines(result.errors)
    if result.fatal:
        return ExitCode.PROVIDER_ERROR
    if result.budget_exceeded:
        return ExitCode.BUDGET_EXCEEDED
    return ExitCode.OK if result.complete else ExitCode.PARTIAL


def _cover_code(result: CoverResult) -> ExitCode:
    """Kod okładki: błąd krytyczny 4, limit 3, nieudana albo odrzucona przez QA 2."""
    if result.errors:
        _fail_lines(result.errors)
    if result.fatal:
        return ExitCode.PROVIDER_ERROR
    if result.budget_exceeded:
        return ExitCode.BUDGET_EXCEEDED
    return ExitCode.OK if result.status == "ok" else ExitCode.PARTIAL


def _models(images: ImageProvider, vision: VisionProvider | None) -> list[str]:
    return [images.model] + ([] if vision is None else [vision.model])


def _stop_after_ideas(target: Path, costs: CostTracker) -> ExitCode:
    """`generate`: same pomysły zużyły limit (FR-10), więc grafiki nie startują."""
    writer = open_book(target)
    message = (
        f"przekroczony limit kosztu książki {format_usd(costs.limit_usd)} już po pomysłach "
        f"(wydano {format_usd(costs.total)})"
    )
    writer.update_status(budget_error=message)
    _fail_lines([message, f"grafiki z wyższym limitem: kdp-studio images {target} --max-cost …"])
    return ExitCode.BUDGET_EXCEEDED


def _report_summary(target: Path, timer: StepTimer, costs: CostTracker, code: ExitCode) -> None:
    """Podsumowanie `generate` (FR-10, NFR-09): strony, koszt i czas każdego kroku i całości."""
    manifest = open_book(target).manifest
    ok = len(manifest.ok_pages)
    failed = sum(p.status == "failed" for p in manifest.pages)
    total = timer.total
    steps = ", ".join(f"{STEP_LABELS[name]} {format_duration(s)}" for name, s in timer.steps)
    kinds = ", ".join(
        f"{COST_LABELS[kind]} {format_usd(amount)}" for kind, amount in costs.by_kind.items()
    )
    typer.echo(
        f"Strony: {ok}/{len(manifest.pages)} gotowe, "
        f"{plural(failed, 'nieudana', 'nieudane', 'nieudanych')}."
    )
    typer.echo(
        f"Koszt: {kinds}; razem {format_usd(costs.spent)} z limitu {format_usd(costs.limit_usd)}."
    )
    typer.echo(f"Czas: {steps}; razem {format_duration(total)}.")
    log_event(
        _log,
        logging.INFO,
        "run_end",
        command="generate",
        exit_code=int(code),
        pages_ok=ok,
        pages_failed=failed,
        duration_s=round(total, 2),
        steps={name: round(s, 2) for name, s in timer.steps},
        cost_usd=costs.spent,
        costs=costs.by_kind,
        max_cost_usd=costs.limit_usd,
    )


# --- Okładka (FR-15) ---------------------------------------------------------------------------

cmyk_converter = cmyk.converter_from  # testy podmieniają na konwerter bez profilu ICC


def _converter(settings: CmykSettings) -> cmyk.CmykConverter:
    """Konwerter z `cmyk_converter` w chwili wywołania: testy CLI go podmieniają."""
    return cmyk_converter(settings)


SelectPagesOpt = Annotated[
    bool | None,
    typer.Option(
        "--select-pages/--no-select-pages",
        help="Bez --cover-page i --thumbnails strony proponuje model z wizją na podstawie "
        "arkusza kontaktowego; --no-select-pages: pierwsza strona i strony rozłożone po książce. "
        "Domyślnie z settings.yaml (cover.select_pages).",
    ),
]
CoverQaOpt = Annotated[
    bool | None,
    typer.Option(
        "--qa/--no-qa",
        help="Model z wizją sprawdza gotową okładkę: brak tekstu poza napisami programu, przód "
        "z wybraną stroną, tył w stylu przodu. Odrzucenie to kod 2. Domyślnie cover.qa.",
    ),
]
BackTextOpt = Annotated[
    bool | None,
    typer.Option(
        "--back-text/--no-back-text",
        help="Opis książki z metadanych na tyle, nad miniaturami. Domyślnie cover.back_text.",
    ),
]


@app.command()
def cover(
    book: BookArg,
    config_file: ConfigFileOpt = None,
    cover_page: Annotated[
        str | None,
        typer.Option(help="Strona na przód, np. 07. Domyślnie propozycja modelu z wizją."),
    ] = None,
    thumbnails: Annotated[
        str | None,
        typer.Option(
            help="3–4 strony na miniatury tyłu, np. 03,12,21. Domyślnie propozycja modelu z wizją."
        ),
    ] = None,
    template: Annotated[
        Path | None,
        typer.Option(help="Szablon z kalkulatora okładek KDP (PNG/JPEG) do kontroli wymiarów."),
    ] = None,
    color: Annotated[
        bool | None,
        typer.Option(
            "--color/--no-color",
            help="Kolorowanie przodu i tło tyłu z grzbietem z modelu obrazu (płatne); "
            "--no-color: szkic bez koloru. Domyślnie z settings.yaml (cover.colorize).",
        ),
    ] = None,
    select_pages: SelectPagesOpt = None,
    qa: CoverQaOpt = None,
    back_text: BackTextOpt = None,
    spine_band: SpineBandOpt = None,
    subtitle_mode: SubtitleModeOpt = None,
    badge_label: BadgeLabelOpt = None,
    badge_shape: BadgeShapeOpt = None,
    badge_corner: BadgeCornerOpt = None,
    title_color: TitleColorOpt = None,
    title_halo: TitleHaloOpt = None,
    title_style: TitleStyleOpt = None,
    tagline: TaglineOpt = None,
    badge_fill: BadgeFillOpt = None,
    badge_text: BadgeTextOpt = None,
    new_images: Annotated[
        bool,
        typer.Option(
            "--new-images",
            help="Nowe grafiki z modelu nawet wtedy, gdy zmieniają się tylko napisy przodu "
            "(--subtitle-mode, --badge-label, --badge-shape, --badge-corner, --badge-fill, "
            "--badge-text, --title-color, --title-halo); bez tej flagi "
            "okładka powstaje wtedy z zapisanych grafik, bez kosztu (FR-31).",
        ),
    ] = False,
    image_provider: ImageProviderOpt = None,
    image_quality: QualityOpt = None,
    max_cost: MaxCostOpt = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Opublikowana książka (FR-28): nowa okładka mimo blokady, tylko z opublikowanym "
            "tytułem, podtytułem i liczbą stron; potem wgraj cover.pdf do KDP.",
        ),
    ] = False,
    log_level: LogLevelOpt = None,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Okładka paperback do KDP: cover.pdf w CMYK, podglądy i strefy (FR-15)."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    request = CoverRequest(
        book=book,
        force=force,
        values=_cli_input(
            image_provider=image_provider,
            log_level=log_level,
            cover=_cli_cover(
                page=cover_page,
                thumbnails=None if thumbnails is None else [thumbnails],
                template=None if template is None else str(template),
                color=color,
                select_pages=select_pages,
                back_text=back_text,
                spine_band=spine_band,
                title_color=title_color,
                title_halo=title_halo,
                title_style=title_style,
                tagline=tagline,
                subtitle_mode=subtitle_mode,
                badge_label=badge_label,
                badge_shape=badge_shape,
                badge_corner=badge_corner,
                badge_fill=badge_fill,
                badge_text=badge_text,
                new_images=new_images or None,
                qa=qa,
                image_quality=image_quality,
                max_cost=max_cost,
            ),
        ),
        names={"cover.page": "--cover-page"},
        config_file=config_file,
    )
    if planned:
        _show_plan(cover_plan(config, request, _plan_progress(as_json), _converter), as_json)
    raise typer.Exit(_cover_code(cover_book(config, request, PROGRESS, _factory(), _converter)))


# --- Opublikowana książka (FR-28) ----------------------------------------------------------------


@app.command()
def published(
    book: BookArg,
    asin: Annotated[
        str | None,
        typer.Option(
            help="ASIN książki w KDP (obowiązkowy): 10 wielkich liter i cyfr, np. B0ABCDEFGH."
        ),
    ] = None,
    isbn: Annotated[
        str | None,
        typer.Option(
            help="ISBN-13 albo ISBN-10, z łącznikami lub bez; zapisywany jako ISBN-13. "
            "Przy poprawce bez flagi zostaje zapisany."
        ),
    ] = None,
    date_: Annotated[
        str | None,
        typer.Option(
            "--date",
            help="Data publikacji RRRR-MM-DD. Domyślnie dzisiejsza, przy poprawce zapisana.",
        ),
    ] = None,
    remove: Annotated[
        bool,
        typer.Option("--remove", help="Zdejmuje oznaczenie publikacji (i blokady)."),
    ] = False,
    log_level: LogLevelOpt = None,
) -> None:
    """Książka opublikowana w KDP (FR-28): ASIN, ISBN i data w manifeście. Od tej chwili tytuł
    i podtytuł są zablokowane, a nowa okładka i zmiana trybu druku wymagają --force. Bez API."""
    config = read_config()
    values = _cli_input(log_level=log_level)
    if remove:
        if asin is not None or isbn is not None or date_ is not None:
            raise _fail(["--remove nie łączy się z --asin, --isbn ani --date"])
        unmark_published(config, UnpublishRequest(book=book, values=values), PROGRESS)
        return
    if asin is None:
        raise _fail(["podaj --asin (ASIN książki z KDP), albo --remove"])
    request = PublishedRequest(book=book, asin=asin, isbn=isbn, date=date_, values=values)
    mark_published(config, request, PROGRESS)


@app.command("market-copy")
def market_copy_command(
    book: BookArg,
    market: Annotated[
        str,
        typer.Option(
            help="Rynek kopii z config/markets.yaml, o innym języku niż rynek książki, np. DE."
        ),
    ],
    output_dir: Annotated[
        Path | None,
        typer.Option(
            help="Katalog, w którym powstaje katalog kopii. Domyślnie ten, w którym leży oryginał."
        ),
    ] = None,
    max_cost: Annotated[
        float | None,
        typer.Option(help="Limit kosztu API kopii w USD (FR-10). Domyślnie z settings.yaml."),
    ] = None,
    plan: PlanOpt = False,
    as_json: JsonOpt = False,
    log_level: LogLevelOpt = None,
) -> None:
    """Kopia gotowej książki na rynek o innym języku (FR-29): te same strony i grafiki okładki,
    tytuł i słowa kluczowe napisane od nowa, opis i teksty A+ przetłumaczone jednym wywołaniem
    modelu tekstowego. Oryginał się nie zmienia."""
    config = read_config()
    request = MarketCopyRequest(
        book=book,
        market=market,
        values=_cli_input(
            output_dir=None if output_dir is None else str(output_dir),
            max_cost=max_cost,
            log_level=log_level,
        ),
    )
    if _plan_wanted(plan, as_json):
        progress = _plan_progress(as_json)
        _show_plan(market_copy_plan(config, request, progress, _converter), as_json)
    result = market_copy(config, request, PROGRESS, _factory(), _converter)
    if not result.complete:
        raise typer.Exit(ExitCode.PARTIAL)


@app.command("pages")
def pages_command(
    book: BookArg,
    add: Annotated[
        int | None,
        typer.Option("--add", help="Liczba nowych stron na końcu książki."),
    ] = None,
    pages: Annotated[
        int | None,
        typer.Option("--pages", help="Docelowa liczba grafik, większa od obecnej (zamiast --add)."),
    ] = None,
    add_scenes: Annotated[
        Path | None,
        typer.Option(
            "--add-scenes",
            help="Plik nowych scen (format --scenes): nowe strony książki z własnymi scenami.",
        ),
    ] = None,
    review_ideas: ReviewOpt = None,
    max_cost: MaxCostOpt = None,
    plan: PlanOpt = False,
    as_json: JsonOpt = False,
    log_level: LogLevelOpt = None,
) -> None:
    """Nowe strony na końcu gotowej książki (FR-32): pomysły najpierw z zapasu, brakujące od
    modelu tekstowego. Grafiki nowych stron robi potem kdp-studio images."""
    config = read_config()
    scenes = None
    if add_scenes is not None:
        try:
            scenes = load_scenes(add_scenes, "--add-scenes")
        except BookInputError as e:
            raise _fail(e.errors) from e
    request = AddPagesRequest(
        book=book,
        add=add,
        pages=pages,
        scenes=scenes,
        values=_cli_input(review_ideas=review_ideas, max_cost=max_cost, log_level=log_level),
    )
    if _plan_wanted(plan, as_json):
        _show_plan(add_pages_plan(config, request), as_json)
    add_pages(config, request, PROGRESS, _factory())


# --- Koszt druku, cena minimalna i tantiemy (FR-16) --------------------------------------------


def _pricing_footer(config: AppConfig) -> str:
    markets = config.markets
    calculator = markets.sources.get("calculator", "kalkulator KDP")
    return (
        f"Szacunek z tabel KDP (sprawdzone {markets.checked}); wiążący jest kalkulator KDP: "
        f"{calculator}"
    )


def _print_price(result: PriceResult, item: MarketPrice) -> None:
    prices = item.quote
    cur = prices.currency
    limit = item.fixed_cost_max_pages
    size = "duży format" if prices.trim == "large" else "format regularny"
    typer.echo(
        f"\n{item.name}, {cur}: {plural(result.images, 'grafika', 'grafiki', 'grafik')}, "
        f"{plural(prices.pages_in_book, 'strona', 'strony', 'stron')} książki "
        f"(druk {'jednostronny' if result.single_sided else 'dwustronny'}), {size}."
    )
    fixed = " (koszt stały)" if item.fixed_cost else ""
    typer.echo(
        f"Koszt druku: {prices.cost_display} {cur}{fixed}. "
        f"Cena minimalna: {prices.min_price} {cur}."
    )
    typer.echo(f"  {'Cena':>9}  {'Stawka':>6}  {'Tantiema':>9}")
    for row in prices.rows:
        label = f"  {row.label}" if row.label else ""
        typer.echo(f"  {row.price:>9}  {row.rate * 100:>5.0f}%  {row.royalty:>9}{label}")
    if item.note:
        _warn([item.note])
    if item.extra_images:
        typer.echo(
            f"Bez wzrostu kosztu druku zmieści się jeszcze "
            f"{plural(item.extra_images, 'grafika', 'grafiki', 'grafik')} "
            f"(koszt stały do {limit} stron)."
        )
    else:
        typer.echo(
            f"Każda kolejna grafika podniesie koszt druku o ok. {item.next_image_cost} {cur} "
            f"(koszt stały tylko do {limit} stron)."
        )
    if item.payback is not None and result.book_cost_usd is not None:
        copies = plural(item.payback.copies, "egzemplarzu", "egzemplarzach", "egzemplarzach")
        typer.echo(
            f"Koszt generowania książki ({format_usd(result.book_cost_usd)}) zwróci się po "
            f"{copies} przy cenie {item.payback.price} {cur}."
        )
    if item.vat:
        typer.echo("Ceny netto: Amazon dolicza do nich VAT, więc klient zapłaci więcej.")


def _step_keywords(
    config: AppConfig, target: Path, provider: TextProvider, costs: CostTracker
) -> None:
    """`kdp-studio keywords`: nowe słowa kluczowe; tytuł, podtytuł i opis zostają bez zmian."""
    writer = open_book(target)
    spec = spec_from_manifest(writer.manifest)
    try:
        ideas = load_ideas(target)
    except BookError as e:
        raise _fail(e.errors) from e
    warn_published(PROGRESS, writer.manifest, ideas.book)
    typer.echo(f"Piszę nowe słowa kluczowe ({provider.name}, {provider.model})…")
    try:
        result = KeywordWriter(provider, config).write(spec, in_page_order(writer.manifest, ideas))
    except ProviderError as e:
        raise _fail([str(e)], ExitCode.PROVIDER_ERROR) from e
    _warn(result.warnings)
    old = KeywordHistory(
        keywords=ideas.book.keywords,
        keyword_plan=ideas.book.keyword_plan,
        replaced_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )
    updated = ideas.model_copy(
        update={"book": result.book, "keyword_history": [*ideas.keyword_history, old]}
    )
    write_json_atomic(target / IDEAS_FILE, updated)
    cost = costs.add("ideas", provider.model, result.usage)
    writer.add_ideas_cost(result.usage, cost)
    log_event(
        _log,
        logging.INFO,
        "keywords_saved",
        keywords=result.book.keywords,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        cost_usd=cost,
    )
    typer.echo("Słowa kluczowe do KDP (po jednym w każdym polu):")
    for number, keyword in enumerate(result.book.keywords, start=1):
        typer.echo(f"  {number}. {keyword}")
    typer.echo(
        f"Zapisano: {target / IDEAS_FILE} (poprzednie w keyword_history), koszt "
        f"{format_usd(cost)}. Tytuł, podtytuł i opis bez zmian."
    )


@app.command()
def keywords(
    book: Annotated[Path, typer.Argument(help="Katalog książki.")],
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
) -> None:
    """Nowe słowa kluczowe, także dla opublikowanej książki: tytuł i podtytuł zostają (FR-03)."""
    config = read_config()
    level = check_log_level(config, log_level)
    provider = _text_provider(config)
    manifest = open_book(book).manifest
    limit = book_limit(config, manifest, max_cost)
    costs = _cost_tracker(config, limit, [provider.model], manifest.cost_usd)
    with book_session(book, level):
        save_limit(config, open_book(book), max_cost, PROGRESS)
        with run_step(PROGRESS, StepTimer(), "keywords", costs):
            _step_keywords(config, book, provider, costs)


@app.command()
def price(
    book: Annotated[
        Path | None,
        typer.Argument(help="Katalog gotowej książki; bez niego --format i --pages."),
    ] = None,
    format: FormatOpt = None,
    pages: PagesOpt = None,
    market: Annotated[
        str | None,
        typer.Option(
            help="Rynki po przecinku, np. US,UK,DE,PL. Domyślnie rynek książki, a przed "
            "generowaniem default_market z settings.yaml."
        ),
    ] = None,
    price: Annotated[
        str | None,
        typer.Option("--price", help="Cena netto do sprawdzenia, w walucie rynku, np. 9.99."),
    ] = None,
    single_sided: SidedOpt = None,
    instructions: InstructionsOpt = None,
) -> None:
    """Koszt druku, cena minimalna i tantiemy z tabel KDP, bez wywołań API (FR-16).

    Dla gotowej książki zapisuje w manifeście cenę na jej rynku.
    """
    config = read_config()
    request = PriceRequest(
        book=book,
        values=_cli_input(
            format=format, pages=pages, single_sided=single_sided, instructions=instructions
        ),
        names={
            "single_sided": "--single-sided/--double-sided",
            "instructions": "--instructions/--no-instructions",
        },
        markets=None if market is None else market.split(","),
        price=None if price is None else parse_price(price),
    )
    result = price_book(config, request, PROGRESS)
    for item in result.markets:
        _print_price(result, item)
    typer.echo(f"\n{_pricing_footer(config)}")


# --- A+ Content (FR-24) ----------------------------------------------------------------------

ColorPageOpt = Annotated[
    bool | None,
    typer.Option(
        "--color-page/--no-color-page",
        help="Pokolorowana strona z modelu obrazu w pierwszej kolumnie (płatna, liczy się do "
        "--max-cost). Domyślnie aplus.color_page z settings.yaml.",
    ),
]
FeatureImagesOpt = Annotated[
    bool | None,
    typer.Option(
        "--feature-images/--no-feature-images",
        help="Kolumny z grafikami z modelu obrazu: motywy z profilu wieku (aplus_features "
        "w ages.yaml), strona książki jako referencja (płatne, liczy się do --max-cost). "
        "Domyślnie aplus.features.source z settings.yaml.",
    ),
]
AplusQaOpt = Annotated[
    bool | None,
    typer.Option(
        "--qa/--no-qa",
        help="Kontrola grafik kolumn z modelu modelem z wizją (kryteria motywu z aplus_features "
        "w ages.yaml); odrzucona grafika powstaje ponownie, a po aplus.features.qa_max_retries "
        "kolumna dostaje stronę książki. Domyślnie aplus.features.qa z settings.yaml.",
    ),
]


AplusLayoutOpt = Annotated[
    str | None,
    typer.Option(
        "--layout",
        help="Układ A+: classic (moduły z aplus.modules) albo banners (trzy duże banery "
        "z napisami na obrazie: okładka, strona przed i po pokolorowaniu, strony książki; tło "
        "i kolorowanie z modelu obrazu są płatne). Domyślnie dotychczasowy układ książki, "
        "a dla nowego A+ aplus.layout z settings.yaml.",
    ),
]


def _aplus_layout(value: str | None) -> AplusLayout | None:
    if value is None or value in get_args(AplusLayout):
        return cast(AplusLayout | None, value)
    raise _fail([f"--layout: nieznany układ {value}; dostępne: {', '.join(get_args(AplusLayout))}"])


def _redo_columns(value: str | None) -> list[int]:
    """Numery kolumn z `--redo-feature`; czy mają grafikę z modelu, sprawdza `AplusRun`."""
    if value is None:
        return []
    items = _redo_list("--redo-feature", value, "numery kolumn, np. 2 albo 2,3")
    wrong = [item for item in items if not (item.isascii() and item.isdigit())]
    if wrong:
        raise _fail([f"--redo-feature: to nie są numery kolumn: {', '.join(wrong)}"])
    return sorted({int(item) for item in items})


@app.command()
def aplus(
    book: BookArg,
    config_file: ConfigFileOpt = None,
    layout: AplusLayoutOpt = None,
    color_page: ColorPageOpt = None,
    feature_images: FeatureImagesOpt = None,
    redo_feature: Annotated[
        str | None,
        typer.Option(
            "--redo-feature",
            help="Kolumny z nową grafiką z modelu, po przecinku (np. 2 albo 2,3). Stara trafia "
            "do aplus/rejected/, a aktualne grafiki pozostałych kolumn zostają. Pozostałe opcje "
            "podaj jak poprzednio (np. --config-file z tabelą porównawczą): od nich zależy, "
            "które strony są w kolumnach.",
        ),
    ] = None,
    qa: AplusQaOpt = None,
    image_quality: QualityOpt = None,
    max_cost: MaxCostOpt = None,
    log_level: LogLevelOpt = None,
    plan_only: PlanOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Grafiki i teksty modułów A+ Content z okładki i stron (FR-24): katalog aplus/ i podgląd
    aplus.html z przyciskami kopiowania. Po okładce; grafiki bez API, teksty jednym wywołaniem."""
    planned = _plan_wanted(plan_only, as_json)
    config = read_config()
    request = AplusRequest(
        book=book,
        redo_features=_redo_columns(redo_feature),
        values=_cli_input(
            log_level=log_level,
            aplus=_cli_aplus(
                layout=_aplus_layout(layout),
                color_page=color_page,
                feature_images=feature_images,
                qa=qa,
                image_quality=image_quality,
                max_cost=max_cost,
            ),
        ),
        config_file=config_file,
    )
    if planned:
        _show_plan(aplus_plan(config, request, _plan_progress(as_json)), as_json)
    raise typer.Exit(_aplus_code(aplus_book(config, request, PROGRESS, _factory())))


def _aplus_code(result: AplusResult) -> ExitCode:
    if result.budget_exceeded:
        return ExitCode.BUDGET_EXCEEDED
    return ExitCode.OK if result.complete else ExitCode.PARTIAL


@app.command()
def profiles(
    kind: Annotated[
        str | None,
        typer.Argument(help="Rodzaj profili: age, style, format albo market. Domyślnie wszystkie."),
    ] = None,
) -> None:
    """Wypisuje dostępne profile wieku, stylu i formatu oraz rynki z opisami (FR-12, FR-19)."""
    if kind is not None and kind not in PROFILE_KINDS:
        raise _fail([f"nieznany rodzaj profili '{kind}'. Dozwolone: {', '.join(PROFILE_KINDS)}"])
    config = read_config()
    kinds: tuple[ProfileKind, ...] = PROFILE_KINDS if kind is None else (kind,)
    for line in format_profiles(config, kinds, default_format=DEFAULT_FORMAT):
        typer.echo(line)


@app.command()
def ui(
    book: Annotated[
        Path | None,
        typer.Argument(help="Katalog książki do otwarcia; bez niego lista książek z --output-dir."),
    ] = None,
    output_dir: Annotated[
        Path | None,
        typer.Option(
            help=f"Katalog z książkami do pokazania na liście. Domyślnie {DEFAULT_OUTPUT_DIR}."
        ),
    ] = None,
) -> None:
    """Interfejs w przeglądarce, tylko na tym komputerze (FR-25); wymaga `uv sync --extra ui`."""
    if find_spec("streamlit") is None:
        raise _fail(["interfejs wymaga dodatku ui: uv sync --extra ui"])
    if book is not None and output_dir is not None:
        raise _fail(["podaj katalog książki albo --output-dir, nie oba naraz"])
    if output_dir is not None and not output_dir.is_dir():
        raise _fail([f"--output-dir: nie ma katalogu {output_dir}"])
    if book is None:
        args = UiArgs((output_dir or Path(DEFAULT_OUTPUT_DIR)).resolve())
    else:
        target = book.resolve()  # także dla `kdp-studio ui .`
        if not (target / MANIFEST_FILE).is_file():
            raise _fail([f"brak {book / MANIFEST_FILE}: to nie jest katalog książki"])
        args = UiArgs(target.parent, target.name)
    if run_ui(args) != 0:
        raise typer.Exit(ExitCode.VALIDATION_ERROR)


def main(argv: Sequence[str] | None = None) -> int:
    """Uruchamia CLI i zwraca kod wyjścia.

    Typer domyślnie kończy błędy użycia (zły typ, nieznana opcja) kodem 2,
    który w spec §9.3 oznacza częściowy wynik. Tu mapujemy je na 1.
    """
    args = list(sys.argv[1:] if argv is None else argv) or ["--help"]
    try:
        result = app(args=args, prog_name="kdp-studio", standalone_mode=False)
    except AppError as e:
        _fail_lines(e.errors)
        return EXIT_CODES[type(e)]
    except typer.TyperException as e:
        show = getattr(e, "show", None)
        if callable(show):
            show()
        else:
            typer.echo(f"Error: {e.format_message()}", err=True)
        return ExitCode.VALIDATION_ERROR
    except typer.Abort:
        typer.echo("Przerwano.", err=True)
        return 130  # konwencja dla SIGINT
    return result if isinstance(result, int) else ExitCode.OK


def run() -> None:
    load_dotenv()  # sekrety z .env (spec §9.2); zmienne środowiskowe mają pierwszeństwo
    sys.exit(main())
