"""Usługa okładki (FR-15, FR-25 UI-6): `cover.pdf` w CMYK, podglądy i wpis w manifeście.

`cover_book()` to `kdp-studio cover`: kontrole bez wywołań API (czcionka tytułu, profil
CMYK, strony, szablon KDP), potem wybór stron modelem z wizją, kolorowanie przodu, tył
z grzbietem, QA i pliki. `cover_plan()` mówi to samo bez wywołań API i bez zmian w plikach
(`--plan`, #90). Okładka powstaje od nowa przy każdym uruchomieniu. Części (`cover_setup()`,
`cover_run()`, `make_cover()`) woła też `generate --cover` pod swoją blokadą.

Profil ICC daje `converter` (domyślnie `cmyk.converter_from`); CLI podaje swój, bo testy
podmieniają go na konwerter bez profilu.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Literal, get_args

import numpy as np
from PIL import Image

from kdp_studio.book_input import CoverInput
from kdp_studio.characters import image_anchors
from kdp_studio.config import (
    BADGE_LABELS,
    BADGE_SHAPES,
    CMYK_PROFILE_ENV,
    COLOR_HELP,
    SUBTITLE_MODES,
    TAGLINE_MAX_CHARS,
    TITLE_COLOR_MODES,
    TITLE_STYLES,
    AppConfig,
    BadgeCorner,
    BadgeCornerChoice,
    BadgeLabel,
    BadgeShapeChoice,
    CmykSettings,
    ConfigError,
    LogLevel,
    SubtitleMode,
    TitleColorMode,
    TitleStyle,
    color_text,
    parse_color,
)
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import (
    LoggedImageProvider,
    LoggedVisionProvider,
    StepTimer,
    log_event,
)
from kdp_studio.pipeline import cmyk
from kdp_studio.pipeline.age_badge import badge_lines, choose_shape, shape_seed
from kdp_studio.pipeline.book import BookError, find_page, load_ideas, spec_from_manifest
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.cover import (
    BadgeRequest,
    CoverBuild,
    CoverError,
    badge_font_variation,
    build_cover,
    front_crop,
    preview,
    thumbnail,
)
from kdp_studio.pipeline.cover_back import EDGE_STRIP_IN, BackPainter
from kdp_studio.pipeline.cover_band import SpineBand, choose_band, overlap_problem
from kdp_studio.pipeline.cover_colors import hex_color
from kdp_studio.pipeline.cover_front import (
    CoverBudgetError,
    CoverColorError,
    FrontColorizer,
    book_style,
    color_prompt,
)
from kdp_studio.pipeline.cover_geometry import (
    CoverGeometry,
    check_template_name,
    compare_template,
    measure_template,
)
from kdp_studio.pipeline.cover_vision import (
    CoverQAResult,
    FrontScene,
    analyze_front,
    check_cover,
    contact_sheet,
    png_bytes,
    propose_pages,
    select_instructions,
)
from kdp_studio.pipeline.cover_vision import qa_instructions as cover_qa_instructions
from kdp_studio.pipeline.fonts import FontError, load_font
from kdp_studio.pipeline.manifest import (
    CoverAgeBadge,
    CoverBackInfo,
    CoverCmykInfo,
    CoverFiles,
    CoverFrontInfo,
    CoverInfo,
    CoverPaletteColor,
    CoverSceneInfo,
    CoverSeamInfo,
    CoverSelectionInfo,
    CoverSpineBandInfo,
    CoverTemplateInfo,
    CoverTextOptions,
    CoverTitleColors,
    CoverTitleLayout,
    Manifest,
    ManifestPage,
    ManifestWriter,
)
from kdp_studio.pipeline.output import RAW_DIR, write_bytes_atomic
from kdp_studio.pipeline.pdf import write_cmyk_pdf
from kdp_studio.pipeline.plan import Estimator, StepPlan, cover_items
from kdp_studio.pipeline.published import cover_errors
from kdp_studio.providers.base import ImageProvider, ProviderError, Usage, VisionProvider
from kdp_studio.providers.saved import SavedImages
from kdp_studio.services.common import (
    Request,
    book_session,
    check_book_file,
    check_log_level,
    image_quality,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.errors import BudgetExceededError, DataError, ProviderFailedError
from kdp_studio.services.fonts import check_glyphs
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    given_limit,
    save_limit,
)
from kdp_studio.services.published import warn_published
from kdp_studio.validation import plural

_log = logging.getLogger(__name__)

COVER_DIR = "cover"

Converter = Callable[[CmykSettings], cmyk.CmykConverter]
TITLE_COLORS: tuple[TitleColorMode, ...] = get_args(TitleColorMode)


# --- Kontrole bez wywołań API --------------------------------------------------------------------


def page_ref(value: str, manifest: Manifest) -> ManifestPage:
    """`7`, `07` albo `page_07` → strona książki."""
    page = find_page(manifest, value)
    if page is None:
        raise DataError(
            [
                f"nie ma strony {value!r}: książka ma strony 1–{len(manifest.pages)} "
                "(podaj numer, np. 07 albo page_07)"
            ]
        )
    return page


@dataclass
class CoverPick:
    """Strony okładki: przód i miniatury tyłu (tylko gotowe strony)."""

    front: ManifestPage
    thumbs: list[ManifestPage]
    selection: Literal["manual", "default", "vision"]
    available: list[ManifestPage]
    manual_front: bool
    manual_thumbs: bool


def cover_pages(
    target: Path,
    manifest: Manifest,
    cover_page: str | None,
    thumbnails: str | None,
    count: int,
) -> CoverPick:
    """Strona na przód i miniatury tyłu; tylko gotowe strony (`ok` z plikiem PNG)."""

    def ready(page: ManifestPage) -> bool:
        return page.status == "ok" and (target / f"{page.name}.png").is_file()

    available = [p for p in manifest.pages if ready(p)]
    errors = []
    if cover_page:
        front = page_ref(cover_page, manifest)
    elif available:
        front = available[0]
    else:
        raise DataError([f"brak gotowych stron: najpierw kdp-studio finalize {target}"])
    if not ready(front):
        errors.append(f"{front.name} nie jest gotowa (status {front.status})")
    if thumbnails:
        thumbs = [page_ref(v, manifest) for v in thumbnails.split(",") if v.strip()]
        if not 3 <= len(thumbs) <= 4:
            errors.append("--thumbnails: podaj 3 albo 4 strony, np. 03,12,21")
        names = [p.name for p in thumbs]
        if len(set(names)) != len(names) or front.name in names:
            errors.append("--thumbnails: strony muszą być różne i inne niż przód")
        errors += [f"{p.name} nie jest gotowa (status {p.status})" for p in thumbs if not ready(p)]
    else:
        rest = [p for p in available if p.name != front.name]
        if len(rest) < count:
            errors.append(f"za mało gotowych stron na {count} miniatury")
        step = len(rest) / max(count, 1)
        thumbs = [rest[int(step * i + step / 2)] for i in range(count)] if rest else []
    if errors:
        raise DataError(errors)
    selection: Literal["manual", "default"] = "manual" if cover_page or thumbnails else "default"
    return CoverPick(front, thumbs, selection, available, bool(cover_page), bool(thumbnails))


def cover_template(template: Path, geometry: CoverGeometry, config: AppConfig) -> CoverTemplateInfo:
    """Kontrola szablonu KDP; rozbieżność to błąd danych."""
    if not template.is_file():
        raise DataError([f"brak pliku szablonu {template}"])
    settings = config.settings.cover
    problems = check_template_name(template, geometry)
    if not problems:  # nazwa już mówi, że szablon jest dla innej książki: bez pomiaru
        try:
            measure = measure_template(template, geometry, settings.template_colors)
        except OSError as e:
            raise DataError([f"nie można odczytać szablonu {template}: {e}"]) from e
        problems = compare_template(measure, geometry, settings.template_tolerance_in)
    if problems:
        raise DataError([f"szablon KDP {template.name} nie pasuje do książki:", *problems])
    return CoverTemplateInfo(file=str(template))


@dataclass
class CoverSetup:
    """Ustawienia okładki sprawdzane przed pierwszym wywołaniem API (czcionka, profil CMYK)."""

    converter: cmyk.CmykConverter
    color: bool
    select: bool
    qa: bool
    back_text: bool
    spine_band: bool
    quality: str
    title_color: str = "palette"  # palette, config albo #RRGGBB
    subtitle_mode: SubtitleMode = "auto"  # FR-31
    badge_label: BadgeLabel = "ages"
    badge_shape: BadgeShapeChoice = "auto"
    badge_corner: BadgeCornerChoice = "auto"
    title_halo: bool = False
    badge_fill: str = "auto"  # auto albo #RRGGBB
    badge_text: str | None = None  # #RRGGBB; None: cover.age_badge.text_rgb
    title_style: TitleStyle = "ribbon"  # #159
    tagline: str | None = None

    @property
    def needs_vision(self) -> bool:
        """Model z wizją: ocena przodu do tła tyłu (przy kolorze), wybór stron, QA."""
        return self.color or self.select or self.qa


def cmyk_settings(settings: CmykSettings) -> CmykSettings:
    """Profil ICC z KDP_STUDIO_CMYK_PROFILE (.env) ma pierwszeństwo przed settings.yaml.

    Własny profil (np. Adobe SWOP v2, którego nie wolno dołączyć do repozytorium) ma inną
    ścieżkę na każdym komputerze, więc trzyma się go poza konfiguracją w repozytorium.
    """
    path = os.environ.get(CMYK_PROFILE_ENV, "").strip()
    if not path:
        return settings
    return settings.model_copy(update={"profile": path})


def cover_setup(
    config: AppConfig,
    color: bool | None,
    select_pages: bool | None,
    qa: bool | None,
    back_text: bool | None,
    spine_band: bool | None,
    quality: str,
    converter: Converter = cmyk.converter_from,
    manual: bool = False,
    title_color: str | None = None,
    subtitle_mode: SubtitleMode | None = None,
    badge_label: BadgeLabel | None = None,
    badge_shape: BadgeShapeChoice | None = None,
    title_halo: bool | None = None,
    badge_fill: str | None = None,
    badge_text: str | None = None,
    badge_corner: BadgeCornerChoice | None = None,
    title_style: TitleStyle | None = None,
    tagline: str | None = None,
) -> CoverSetup:
    """Flagi okładki (domyślnie z settings.yaml) i kontrole bez wywołań API."""
    settings = config.settings.cover
    if not settings.title_font_path.is_file():
        raise DataError([f"brak czcionki tytułu {settings.title_font_path} (cover.title_font)"])
    colors = _text_colors(title_color, badge_fill, badge_text)
    for flag, value, allowed in (
        ("--subtitle-mode", subtitle_mode, SUBTITLE_MODES),
        ("--badge-label", badge_label, BADGE_LABELS),
        ("--badge-shape", badge_shape, ("auto", *BADGE_SHAPES)),
        ("--badge-corner", badge_corner, ("auto", *get_args(BadgeCorner))),
        ("--title-style", title_style, TITLE_STYLES),
    ):
        if value not in (None, *allowed):
            raise DataError(
                [f"{flag}: nieznana wartość {value!r}; dozwolone: {', '.join(allowed)}"]
            )
    given = settings.tagline if tagline is None else tagline
    tagline = " ".join((given or "").split()) or None  # --tagline "": bez hasła
    if tagline is not None and len(tagline) > TAGLINE_MAX_CHARS:
        raise DataError([f"--tagline: najwyżej {TAGLINE_MAX_CHARS} znaków"])
    band = settings.spine_band.enabled if spine_band is None else spine_band
    problem = overlap_problem(config.settings.kdp_cover, settings) if band else None
    if problem is not None:
        raise DataError([problem])
    try:
        converted = converter(cmyk_settings(settings.cmyk))
    except cmyk.CmykError as e:
        raise DataError([str(e)]) from e
    return CoverSetup(
        converter=converted,
        color=settings.colorize if color is None else color,
        select=(settings.select_pages if select_pages is None else select_pages) and not manual,
        qa=settings.qa if qa is None else qa,
        back_text=settings.back_text if back_text is None else back_text,
        spine_band=band,
        quality=quality,
        title_color=settings.title_color if colors.title_color is None else colors.title_color,
        subtitle_mode=settings.subtitle if subtitle_mode is None else subtitle_mode,
        badge_label=settings.age_badge.label if badge_label is None else badge_label,
        badge_shape=settings.age_badge.shape if badge_shape is None else badge_shape,
        title_halo=settings.title_halo if title_halo is None else title_halo,
        badge_fill=settings.age_badge.fill if colors.badge_fill is None else colors.badge_fill,
        badge_text=colors.badge_text,
        badge_corner="auto" if badge_corner is None else badge_corner,
        title_style=settings.title_layout.type_style if title_style is None else title_style,
        tagline=tagline,
    )


@dataclass(frozen=True)
class _TextColors:
    title_color: str | None
    badge_fill: str | None
    badge_text: str | None


def _text_colors(
    title_color: str | None, badge_fill: str | None, badge_text: str | None
) -> _TextColors:
    """Kolory napisów z flag: tryb albo kolor zapisany jako #RRGGBB (wszystkie błędy naraz)."""
    errors = []
    values: list[str | None] = []
    for flag, value, modes in (
        ("--title-color", title_color, TITLE_COLOR_MODES),
        ("--badge-fill", badge_fill, ("auto",)),
        ("--badge-text", badge_text, ()),
    ):
        if value is None or value in modes:
            values.append(value)
            continue
        try:
            values.append(color_text(parse_color(value)))
        except ValueError:
            allowed = ", ".join(modes) + " albo kolor" if modes else "kolor"
            errors.append(
                f"{flag}: nieznana wartość {value!r}; dozwolone: {allowed} ({COLOR_HELP})"
            )
            values.append(None)
    if errors:
        raise DataError(errors)
    return _TextColors(*values)


def badge_problems(config: AppConfig, market: str, age: str, mode: SubtitleMode) -> list[str]:
    """Plakietka z wiekiem (FR-31) przed wywołaniem API: profil dla dorosłych jej nie ma,
    a rynek bez `terms.age_badge` nie ma jej tekstów (kod 1)."""
    if mode in ("text", "none"):
        return []
    profile = config.ages.get(age)
    if profile is None or profile.age_range is None:
        if mode == "auto":
            return []
        return [
            f"--subtitle-mode {mode}: profil {age} jest dla dorosłych i nie ma plakietki "
            "z wiekiem; użyj text albo auto"
        ]
    if config.markets.markets[market].terms.age_badge is None:
        return [
            f"--subtitle-mode {mode}: rynek {market} nie ma tekstów plakietki z wiekiem "
            "(terms.age_badge w config/markets.yaml); użyj --subtitle-mode text"
        ]
    cover = config.settings.cover
    variation = badge_font_variation(cover)
    try:
        load_font(cover.title_font_path, 10, variation)
    except FontError as e:
        return [f"plakietka z wiekiem: {e} (cover.age_badge.font_variation)"]
    return []


def badge_request(
    config: AppConfig, spec: BookSpec, ideas: BookIdeas, setup: CoverSetup
) -> BadgeRequest | None:
    """Linie, kształt i ziarno plakietki; None, gdy książka jej nie ma (dorośli albo rynek
    bez tekstów). Czy ją rysować, decyduje tryb podtytułu."""
    terms = config.markets.markets[spec.market].terms.age_badge
    lines = badge_lines(terms, setup.badge_label, config.ages[spec.age].age_range)
    if lines is None:
        return None
    words = [*ideas.theme_anchors, ideas.book.title]
    shape = choose_shape(config.settings.cover.age_badge, setup.badge_shape, words)
    return BadgeRequest(
        lines,
        shape,
        shape_seed(ideas.book.title),
        corner=None if setup.badge_corner == "auto" else setup.badge_corner,
        fill=None if setup.badge_fill == "auto" else parse_color(setup.badge_fill),
        text=None if setup.badge_text is None else parse_color(setup.badge_text),
    )


def badge_text(config: AppConfig, spec: BookSpec, setup: CoverSetup) -> str:
    """Linie plakietki do kontroli znaków czcionki (pusto, gdy jej nie będzie)."""
    if setup.subtitle_mode in ("text", "none"):
        return ""
    terms = config.markets.markets[spec.market].terms.age_badge
    lines = badge_lines(terms, setup.badge_label, config.ages[spec.age].age_range)
    return "" if lines is None else "\n".join(lines)


def cover_geometry(config: AppConfig, manifest: Manifest) -> CoverGeometry:
    """Geometria okładki; liczba stron do grzbietu z `interior.pdf` (FR-22), jeśli powstał."""
    layout = manifest.layout
    interior = manifest.interior
    return CoverGeometry(
        trim_in=layout.trim_in,
        pages_in_book=layout.pages_in_book if interior is None else interior.pages,
        kdp=config.settings.kdp_cover,
        key_margin_in=config.settings.cover.key_margin_in,
        dpi=layout.dpi,
    )


def cover_texts(target: Path, back_text: bool) -> str:
    """Teksty okładki z metadanych (tytuł, podtytuł i opis na tyle) do kontroli znaków."""
    try:
        book = load_ideas(target).book
    except BookError as e:
        raise DataError(e.errors) from e
    return "\n".join([book.title, book.subtitle, book.description if back_text else ""])


# --- Przebieg ----------------------------------------------------------------------------------


@dataclass
class CoverRun:
    """Wszystko, czego potrzebuje `make_cover`; dostawcy tworzeni przed pierwszym wywołaniem."""

    target: Path
    writer: ManifestWriter
    geometry: CoverGeometry
    config: AppConfig
    converter: cmyk.CmykConverter
    pick: CoverPick
    ideas: BookIdeas
    spec: BookSpec
    progress: Progress
    template: Path | None = None
    template_info: CoverTemplateInfo | None = None
    colorizer: FrontColorizer | None = None
    painter: BackPainter | None = None
    vision: VisionProvider | None = None
    select: bool = False  # propozycja stron modelem z wizją
    qa: bool = False
    back_text: bool = False
    costs: CostTracker | None = None
    cost_start: float = 0.0  # wydatki uruchomienia przed okładką (generate --cover)
    title_color: str = "palette"
    saved: bool = False  # FR-29: grafiki z modelu odczytane z okładki oryginału
    subtitle_mode: SubtitleMode = "text"  # FR-31
    badge: BadgeRequest | None = None
    badge_label: BadgeLabel = "ages"
    badge_shape: BadgeShapeChoice = "auto"
    badge_corner: BadgeCornerChoice = "auto"
    title_halo: bool = False
    badge_fill: str = "auto"
    badge_text: str | None = None
    title_style: TitleStyle = "none"
    tagline: str | None = None


def _spend(costs: CostTracker, model: str, usage: Usage) -> None:
    costs.add("images", model, usage)


def _analyze_front(
    vision: VisionProvider, bands: int, costs: CostTracker, front: Image.Image
) -> FrontScene:
    scene = analyze_front(vision, front, bands)
    costs.add("qa", vision.model, scene.usage)
    return scene


def _band_chooser(
    geometry: CoverGeometry, config: AppConfig, setup: CoverSetup
) -> Callable[[np.ndarray, np.ndarray], SpineBand | None]:
    """Wybór koloru pasa na grzbiecie (`cover.spine_band`) dla tej okładki."""
    settings = config.settings.cover
    return partial(
        choose_band,
        rect=geometry.spine_band_px(settings.spine_band.overlap_in),
        strip_px=max(2, round(EDGE_STRIP_IN * geometry.dpi)),
        settings=settings,
        print_delta=partial(
            cmyk.print_delta_e,
            converter=setup.converter,
            max_ink_pct=settings.cmyk.max_total_ink_pct,
        ),
    )


def cover_run(
    target: Path,
    writer: ManifestWriter,
    config: AppConfig,
    geometry: CoverGeometry,
    setup: CoverSetup,
    pick: CoverPick,
    images: ImageProvider | None,
    vision: VisionProvider | None,
    costs: CostTracker | None,
    progress: Progress,
    template: Path | None = None,
    template_info: CoverTemplateInfo | None = None,
) -> CoverRun:
    """Złożenie okładki z gotowymi (opakowanymi w log) dostawcami; bez wywołań API."""
    settings = config.settings
    try:
        ideas = load_ideas(target)
    except BookError as e:
        raise DataError(e.errors) from e
    spec = spec_from_manifest(writer.manifest)
    run = CoverRun(
        target=target,
        writer=writer,
        geometry=geometry,
        config=config,
        converter=setup.converter,
        pick=pick,
        ideas=ideas,
        spec=spec,
        progress=progress,
        template=template,
        template_info=template_info,
        vision=vision,
        select=setup.select,
        qa=setup.qa,
        back_text=setup.back_text,
        costs=costs,
        cost_start=costs.spent if costs is not None else 0.0,
        title_color=setup.title_color,
        subtitle_mode=setup.subtitle_mode,
        badge=badge_request(config, spec, ideas, setup),
        badge_label=setup.badge_label,
        badge_shape=setup.badge_shape,
        badge_corner=setup.badge_corner,
        title_halo=setup.title_halo,
        badge_fill=setup.badge_fill,
        badge_text=setup.badge_text,
        title_style=setup.title_style,
        tagline=setup.tagline,
    )
    if images is not None and costs is not None:
        raw_dir = target / COVER_DIR / RAW_DIR
        spend = partial(_spend, costs, images.model)
        run.colorizer = FrontColorizer(
            provider=images,
            quality=setup.quality,
            prompt=color_prompt(spec, config),
            settings=settings.cover,
            raw_dir=raw_dir,
            over_budget=costs.over_budget,
            spend=spend,
        )
        assert vision is not None
        run.painter = BackPainter(
            provider=images,
            quality=setup.quality,
            style=book_style(spec, config),
            theme=image_anchors(ideas.theme_anchors, run.spec.characters),
            settings=settings.cover,
            geometry=geometry,
            raw_dir=raw_dir,
            analyze=partial(_analyze_front, vision, settings.cover.seam_bands, costs),
            choose_band=_band_chooser(geometry, config, setup) if setup.spine_band else None,
            over_budget=costs.over_budget,
            spend=spend,
        )
    return run


@dataclass(frozen=True)
class CoverResult:
    status: Literal["ok", "qa_failed", "failed"]
    pdf: str | None  # ścieżka cover.pdf względem książki; None: okładka nie powstała
    front_page: str
    thumbnails: list[str]
    cost_usd: float  # koszt okładki
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)  # nieudana okładka albo QA, z podpowiedzią
    fatal: bool = False  # błąd krytyczny dostawcy (w CLI kod 4)
    budget_exceeded: bool = False  # limit kosztu książki (kod 3)

    @property
    def complete(self) -> bool:
        return self.status == "ok" and not self.errors


def _propose_cover_pages(run: CoverRun) -> CoverSelectionInfo | None:
    """Propozycja stron modelem z wizją; strony podane ręcznie zostają. Błąd niekrytyczny:
    wybór domyślny z ostrzeżeniem (None)."""
    assert run.vision is not None and run.costs is not None
    pick, target = run.pick, run.target
    numbers = {p.name: i for i, p in enumerate(run.writer.manifest.pages, start=1)}
    by_number = {i: p for i, p in enumerate(run.writer.manifest.pages, start=1)}
    excluded = {p.name for p in pick.thumbs} if pick.manual_thumbs else set()
    on_sheet = [p for p in pick.available if p.name not in excluded]
    settings = run.config.settings.cover
    sheet = contact_sheet(
        [(numbers[p.name], target / f"{p.name}.png") for p in on_sheet], settings.title_font_path
    )
    path = target / COVER_DIR / RAW_DIR / "contact_sheet.png"
    write_bytes_atomic(path, png_bytes(sheet))
    if run.costs.over_budget():
        raise CoverBudgetError("przekroczony limit kosztu przed wyborem stron okładki")
    count = 0 if pick.manual_thumbs else len(pick.thumbs)
    fixed_front = numbers[pick.front.name] if pick.manual_front else None
    run.progress.info(f"Wybieram strony okładki ({run.vision.name}, {run.vision.model})…")
    try:
        choice = propose_pages(
            run.vision,
            sheet,
            select_instructions(run.spec, run.config, run.ideas.book.title, count, fixed_front),
            [numbers[p.name] for p in on_sheet],
            count,
            fixed_front,
            numbers[pick.front.name],
            [] if pick.manual_thumbs else [numbers[p.name] for p in pick.thumbs],
        )
    except ProviderError as e:
        if e.fatal:
            raise
        warn(
            run.progress,
            [f"propozycja stron modelem z wizją nie powiodła się ({e}); wybór domyślny"],
        )
        return None
    run.costs.add("qa", run.vision.model, choice.usage)
    pick.front = by_number[choice.front]
    if not pick.manual_thumbs:
        pick.thumbs = [by_number[n] for n in choice.thumbnails]
    pick.selection = "vision"
    return CoverSelectionInfo(
        model=run.vision.model,
        reason=choice.reason,
        contact_sheet=path.relative_to(target).as_posix(),
        usage=choice.usage,
        warnings=choice.warnings,
    )


@dataclass(frozen=True)
class _QaOutcome:
    result: CoverQAResult | None
    error: str | None
    usage: Usage | None
    fatal: bool = False
    budget: bool = False

    @property
    def passed(self) -> bool:
        return self.error is None and (self.result is None or self.result.passed)


def _cover_qa(run: CoverRun, rgb: Image.Image, build: CoverBuild, thumb: Image.Image) -> _QaOutcome:
    """QA gotowej okładki (`--qa`), z miniaturką przodu (kryterium `thumbnail`)."""
    assert run.vision is not None and run.costs is not None
    if run.costs.over_budget():
        return _QaOutcome(None, "przekroczony limit kosztu przed QA okładki", None, budget=True)
    ideas = {idea.id: idea for idea in run.ideas.pages}
    book = run.ideas.book
    instructions = cover_qa_instructions(
        book.title,
        book.subtitle if "subtitle" in build.placements else "",
        build.spine_text,
        build.back_text,
        ideas.get(run.pick.front.idea_id),
        spine_band=build.spine_band is not None,
        thumbnail_px=thumb.width,
        age_badge=None if build.age_badge is None else build.age_badge.lines,
        title_phrase=None if build.title_layout is None else build.title_layout.parts.phrase,
        tagline=build.tagline,
    )
    run.progress.info("Sprawdzam okładkę (QA)…")
    try:
        result, usage = check_cover(run.vision, rgb, instructions, thumb)
    except ProviderError as e:
        return _QaOutcome(None, str(e), None, fatal=e.fatal)
    run.costs.add("qa", run.vision.model, usage)
    return _QaOutcome(result, None, usage)


def _cover_cost_text(run: CoverRun, cost: float) -> str:
    """Koszt okładki i, przy osobnym `cover`, koszt całej książki względem limitu (FR-10)."""
    costs = run.costs
    text = f"Koszt okładki: {format_usd(cost)}"
    if costs is not None:
        text += f"; książka: {format_usd(costs.total)} z limitu {format_usd(costs.limit_usd)}"
    return f"{text}."


def _record_failed_cover(
    run: CoverRun, error: Exception, selection_info: CoverSelectionInfo | None
) -> float:
    """Nieudana okładka w manifeście, z kosztem wywołań modeli doliczonym do książki."""
    costs, pick = run.costs, run.pick
    cost = costs.spent - run.cost_start if costs is not None else 0.0
    run.writer.manifest.cover = CoverInfo(
        status="failed",
        error=str(error),
        geometry=run.geometry.summary(),
        front_page=pick.front.name,
        thumbnails=[p.name for p in pick.thumbs],
        selection=pick.selection,
        selection_info=selection_info,
        title=run.ideas.book.title,
        subtitle=run.ideas.book.subtitle,
        spine_text=False,
        front=_front_info(run.target, run.colorizer, None),
        back=_back_info(run.target, run.painter, None),
        cost_usd=round(cost, 6),
    )
    run.writer.manifest.cost_usd = round(run.writer.manifest.cost_usd + cost, 6)
    run.writer.save()
    if costs is not None:
        run.progress.info(_cover_cost_text(run, cost))
    return cost


def make_cover(run: CoverRun) -> CoverResult:
    """Okładka z przygotowanego przebiegu, bez blokady (w `generate` pod wspólną).

    Błąd układu albo czcionki to DataError (po zapisaniu kosztu, jeśli już coś wydano)."""
    target, writer, geometry, config = run.target, run.writer, run.geometry, run.config
    colorizer, painter, costs, pick = run.colorizer, run.painter, run.costs, run.pick
    progress = run.progress
    settings = config.settings.cover
    title, subtitle = run.ideas.book.title, run.ideas.book.subtitle
    width_in, height_in = geometry.size_in
    width_px, height_px = geometry.size_px
    progress.info(
        f'Okładka: {width_in:.3f}" × {height_in:.3f}" ({width_px} × {height_px} px, '
        f'{geometry.dpi} DPI), grzbiet {geometry.spine_in:.4f}" '
        f"({plural(geometry.pages_in_book, 'strona', 'strony', 'stron')})."
    )
    selection_info = None
    try:
        if run.select:
            selection_info = _propose_cover_pages(run)
        if colorizer is not None:
            # Scena strony na przód znana dopiero po wyborze stron (model z wizją albo ręcznie).
            ideas = {idea.id: idea for idea in run.ideas.pages}
            front_idea = ideas.get(pick.front.idea_id)
            colorizer.prompt = color_prompt(
                run.spec, config, front_idea.scene if front_idea is not None else None
            )
            limit = (
                f"limit książki {format_usd(costs.limit_usd)}, wydano dotąd "
                f"{format_usd(costs.total)}"
                if costs is not None
                else "bez limitu"
            )
            progress.info(
                "Składam okładkę z zapisanych grafik (bez wywołań API)…"
                if run.saved
                else f"Koloruję przód ({colorizer.provider.name}, {colorizer.provider.model}, "
                f"jakość {colorizer.quality}, {limit})…"
            )
        build = build_cover(
            geometry,
            settings,
            target / f"{pick.front.name}.png",
            [target / f"{p.name}.png" for p in pick.thumbs],
            title,
            subtitle,
            colorize=colorizer,
            paint_back=painter,
            back_text=run.ideas.book.description if run.back_text else None,
            spine_band=None if painter is None else lambda: painter.band,
            title_color=run.title_color,
            subtitle_mode=run.subtitle_mode,
            badge=run.badge,
            title_halo=run.title_halo,
            title_style=run.title_style,
            phrases=(config.markets.markets[run.spec.market].terms.coloring_book,),
            tagline=run.tagline,
            print_delta=partial(
                cmyk.print_delta_e,
                converter=run.converter,
                max_ink_pct=settings.cmyk.max_total_ink_pct,
            ),
        )
    except (CoverColorError, CoverBudgetError, ProviderError) as e:
        cost = _record_failed_cover(run, e, selection_info)
        return CoverResult(
            status="failed",
            pdf=None,
            front_page=pick.front.name,
            thumbnails=[p.name for p in pick.thumbs],
            cost_usd=cost,
            errors=[f"okładka: {e}", f"spróbuj ponownie: kdp-studio cover {target}"],
            fatal=isinstance(e, ProviderError),
            budget_exceeded=isinstance(e, CoverBudgetError),
        )
    except (CoverError, FontError) as e:
        # Błąd układu może przyjść już po kolorowaniu i wyborze stron: wydane pieniądze
        # muszą trafić do kosztu książki (FR-10), inaczej następne uruchomienie liczy za mało.
        if costs is not None and costs.spent > run.cost_start:
            _record_failed_cover(run, e, selection_info)
        raise DataError([f"okładka: {e}"]) from e
    for note in build.notes:
        progress.info(note)
    out = target / COVER_DIR
    out.mkdir(exist_ok=True)
    rgb = cmyk.rgb_preview(build.layers.color, build.layers.black, build.layers.paper)
    thumb = thumbnail(front_crop(rgb, geometry), settings.thumbnail_check_px)
    qa = _cover_qa(run, rgb, build, thumb) if run.qa else _QaOutcome(None, None, None)
    result = cmyk.compose_cmyk(
        build.layers.color,
        build.layers.black,
        build.layers.paper,
        run.converter,
        settings.cmyk.max_total_ink_pct,
    )
    proof = run.converter.to_rgb(result.image)
    gamut, changed = cmyk.gamut_map(rgb, proof, settings.cmyk.gamut_warn_delta_e)
    area_pct = round(float(changed.mean() * 100), 2)
    left, top, right, bottom = build.placements["title"]
    title_changed = float(changed[top:bottom, left:right].mean() * 100) if right > left else 0.0
    warnings = list(build.warnings)
    if selection_info is not None:
        warnings += selection_info.warnings
    if colorizer is not None:
        warnings += colorizer.warnings
    if painter is not None:
        warnings += painter.warnings
    if area_pct > settings.cmyk.gamut_warn_area_pct:
        warnings.append(
            f"kolory zmienią się w druku na {area_pct:g}% powierzchni "
            f"(ΔE > {settings.cmyk.gamut_warn_delta_e:g}); obejrzyj {COVER_DIR}/cover_gamut.png"
        )
    if title_changed > 1.0:
        warnings.append("kolory tytułu zmienią się w druku; obejrzyj cover_gamut.png")
    if qa.result is not None and not qa.result.passed:
        warnings.append(f"QA odrzuciła okładkę: {qa.result.summary()}")
    if qa.error is not None:
        warnings.append(f"QA okładki nie powiodła się: {qa.error}")

    files = CoverFiles(
        pdf=f"{COVER_DIR}/cover.pdf",
        png=f"{COVER_DIR}/cover.png",
        front=f"{COVER_DIR}/front.png",
        proof=f"{COVER_DIR}/cover_proof.png",
        gamut=f"{COVER_DIR}/cover_gamut.png",
        preview=f"{COVER_DIR}/cover_preview.png",
        thumb=f"{COVER_DIR}/thumb.png",
    )
    dpi = (geometry.dpi, geometry.dpi)
    write_cmyk_pdf(target / files.pdf, result.image, geometry.size_in, geometry.bleed)
    rgb.save(target / files.png, dpi=dpi)
    front_crop(rgb, geometry).save(target / files.front, dpi=dpi)
    assert files.thumb is not None
    thumb.save(target / files.thumb)
    proof.save(target / files.proof, dpi=dpi)
    gamut.save(target / files.gamut, dpi=dpi)
    preview(rgb, geometry, run.template).save(target / files.preview, dpi=dpi)

    cmyk_config = settings.cmyk
    profile_path = cmyk_config.profile_path
    info = CoverInfo(
        status="ok" if qa.passed else "qa_failed",
        geometry=geometry.summary(),
        front_page=pick.front.name,
        thumbnails=[p.name for p in pick.thumbs],
        selection=pick.selection,
        selection_info=selection_info,
        title=title,
        subtitle=subtitle,
        spine_text=build.spine_text,
        placements=build.placements,
        template=run.template_info,
        front=_front_info(target, colorizer, build),
        back=_back_info(target, painter, build),
        spine_band=_spine_band_info(run, build),
        back_text=build.back_text,
        title_width=build.title_width,
        title_colors=_title_colors_info(build),
        title_layout=_title_layout_info(build),
        tagline=build.tagline,
        subtitle_mode=build.subtitle_mode,
        text_options=text_options(run),
        subtitle_thumb_px=build.subtitle_thumb_px,
        age_badge=_age_badge_info(run, build),
        palette=[CoverPaletteColor(rgb=c.rgb, share=c.share) for c in build.palette],
        qa=qa.result,
        qa_error=qa.error,
        qa_usage=qa.usage,
        cmyk=CoverCmykInfo(
            profile=run.converter.name,
            profile_file=str(profile_path) if profile_path is not None else None,
            profile_sha256=run.converter.sha256,
            rendering_intent=cmyk_config.rendering_intent,
            black_point_compensation=cmyk_config.black_point_compensation,
            max_total_ink_limit_pct=cmyk_config.max_total_ink_pct,
            max_total_ink_pct=result.max_total_ink_pct,
            ink_limited_pct=result.ink_limited_pct,
            gamut_warn_delta_e=cmyk_config.gamut_warn_delta_e,
            gamut_area_pct=area_pct,
            title_gamut_warning=title_changed > 1.0,
        ),
        files=files,
        warnings=warnings,
        cost_usd=round(costs.spent - run.cost_start, 6) if costs is not None else 0.0,
    )
    writer.manifest.cover = info
    writer.manifest.cost_usd = round(writer.manifest.cost_usd + info.cost_usd, 6)
    writer.save()
    log_event(
        _log,
        logging.INFO,
        "cover_done",
        front_page=pick.front.name,
        thumbnails=info.thumbnails,
        selection=pick.selection,
        spine_text=build.spine_text,
        geometry=info.geometry,
        max_total_ink_pct=result.max_total_ink_pct,
        gamut_area_pct=area_pct,
        warnings=warnings,
        colorized=build.colorized,
        contour_match=build.contour_match,
        back_painted=build.back_painted,
        seam_passed=info.back.seam_passed if info.back is not None else None,
        spine_band=None if info.spine_band is None else info.spine_band.rgb,
        title_width=build.title_width,
        title_colors=None if info.title_colors is None else info.title_colors.model_dump(),
        subtitle_mode=build.subtitle_mode,
        age_badge=None if info.age_badge is None else info.age_badge.model_dump(),
        title_layout=None if info.title_layout is None else info.title_layout.model_dump(),
        palette=[hex_color(c.rgb) for c in build.palette],
        qa_pass=qa.result.passed if qa.result is not None else None,
        cost_usd=info.cost_usd,
    )
    _report(run, info, build, selection_info, result, area_pct, qa.result)
    warn(progress, warnings)
    progress.info(f"Okładka do KDP: {target / files.pdf}")
    progress.info(
        f"Podglądy: {target / files.preview} (strefy), {target / files.proof} (symulacja druku), "
        f"{target / files.gamut} (zmiany kolorów), {target / files.front} (przód), "
        f"{target / files.thumb} (miniaturka jak w wynikach Amazona)."
    )
    progress.info(
        "Pamiętaj: druk różni się od ekranu, więc ostateczną kontrolą kolorów jest egzemplarz "
        "próbny zamówiony w KDP."
    )
    errors = [] if not (qa.fatal or qa.budget) else [f"QA okładki: {qa.error}"]
    return CoverResult(
        status=info.status,
        pdf=files.pdf,
        front_page=info.front_page,
        thumbnails=info.thumbnails,
        cost_usd=info.cost_usd,
        warnings=warnings,
        errors=errors,
        fatal=qa.fatal,
        budget_exceeded=qa.budget,
    )


def _report(
    run: CoverRun,
    info: CoverInfo,
    build: CoverBuild,
    selection_info: CoverSelectionInfo | None,
    result: cmyk.CmykResult,
    area_pct: float,
    qa_result: CoverQAResult | None,
) -> None:
    progress, pick, settings = run.progress, run.pick, run.config.settings.cover
    colorizer, painter, geometry = run.colorizer, run.painter, run.geometry
    how = {
        "default": "domyślny wybór; inne strony: --cover-page i --thumbnails",
        "manual": "wybór ręczny",
        "vision": "propozycja modelu z wizją"
        + (f": {selection_info.reason}" if selection_info and selection_info.reason else ""),
    }[pick.selection]
    progress.info(f"Przód: {pick.front.name}; miniatury: {', '.join(info.thumbnails)} ({how}).")
    minimum = max(settings.spine_text_min_pages, geometry.kdp.spine_text_kdp_min_pages)
    spine = "tak" if build.spine_text else f"nie (od {minimum} stron)"
    progress.info(f"Tekst na grzbiecie: {spine}.")
    if build.colorized and colorizer is not None:
        contours = "nałożone kontury 300 DPI" if build.contours_overlay else "kontury z modelu"
        if build.register_cc is not None:
            contours = f"obraz dopasowany do szkicu, {contours}"
        progress.info(
            f"Przód pokolorowany ({plural(colorizer.attempts, 'próba', 'próby', 'prób')}, "
            f"zgodność konturów {build.contour_match:.0%}, {contours})."
        )
    else:
        progress.info("Przód: szkic bez koloru (--no-color).")
    if build.back_painted and painter is not None and painter.chosen is not None:
        seam = painter.seams[-1] if painter.seams else None
        used = next((s for s in painter.seams if s.passed), seam)
        seam_text = (
            f", styk z przodem ΔE {used.max_delta_e:g} (próg {settings.seam_max_delta_e:g})"
            if used is not None
            else ""
        )
        how = "dorysowane do przodu" if painter.mode == "outpaint" else "z przodem jako wzorem"
        progress.info(
            f"Tył i grzbiet z modelu, {how} ({plural(painter.attempts, 'próba', 'próby', 'prób')}"
            f"{seam_text})."
        )
    if info.spine_band is not None:
        band = info.spine_band
        origin = (
            f"kolor z przodu, {band.share:.1%} okładki"
            if band.source == "palette"
            else "kolor z cover.spine_band.color_rgb"
        )
        progress.info(
            f'Pas na grzbiecie: {hex_color(band.rgb)} ({origin}), szerokość {band.width_in:.3f}" '
            f'(zakładka {band.overlap_in:g}" z każdej strony), ΔE od tła {band.delta_e:g}.'
        )
    if run.costs is not None:
        progress.info(_cover_cost_text(run, info.cost_usd))
    progress.info(
        f"Tytuł: {build.title_width:.0%} szerokości przodu; w miniaturze "
        f"{settings.thumbnail_check_px} px litery {build.title_thumb_px:g} px, "
        f"kontrast {build.title_contrast:g}:1."
    )
    layout = build.title_layout
    if layout is not None:
        parts = " | ".join(
            p for p in (layout.parts.before, f"[{layout.parts.phrase}]", layout.parts.after) if p
        )
        where = "u dołu przodu" if layout.position == "bottom" else "w pasie tytułu"
        progress.info(
            f"Tytuł z wyróżnioną frazą ({layout.style}, {where}): {parts}; "
            f"kolor {hex_color(layout.fill)}."
        )
    colors = build.title_colors
    if colors is not None:
        origin = {"palette": "z grafiki", "config": "z ustawień", "manual": "podane ręcznie"}[
            colors.source
        ]
        progress.info(
            f"Kolory tytułu {origin}: tytuł {hex_color(colors.title)}, "
            f"podtytuł {hex_color(colors.subtitle)}."
        )
    if build.palette:
        shown = ", ".join(f"{hex_color(c.rgb)} {c.share:.0%}" for c in build.palette)
        progress.info(f"Paleta przodu ({len(build.palette)}): {shown}.")
    if run.template_info is not None:
        name = run.template.name if run.template else ""
        progress.info(f"Szablon KDP {name}: zgodny z geometrią.")
    cmyk_config = settings.cmyk
    progress.info(
        f"CMYK: {run.converter.name} ({cmyk_config.rendering_intent}), suma farb maks. "
        f"{result.max_total_ink_pct:g}% (limit {cmyk_config.max_total_ink_pct}%), "
        f"zmiana koloru w druku na {area_pct:g}% powierzchni."
    )
    if qa_result is not None and qa_result.passed:
        progress.info("QA okładki: zaakceptowana.")


def _front_info(
    target: Path, colorizer: FrontColorizer | None, build: CoverBuild | None
) -> CoverFrontInfo:
    info = CoverFrontInfo(colorized=build.colorized if build is not None else False)
    if colorizer is not None:
        info.provider, info.model = colorizer.provider.name, colorizer.provider.model
        info.quality, info.aspect, info.prompt = (
            colorizer.quality,
            colorizer.aspect,
            colorizer.prompt,
        )
        info.attempts, info.errors, info.usage = (
            colorizer.attempts,
            colorizer.errors,
            colorizer.usage,
        )
        info.raw_files = [p.relative_to(target).as_posix() for p in colorizer.raw_files]
        info.title_band_edges = colorizer.band_edges
    if build is not None:
        info.contour_match, info.contours_overlay = build.contour_match, build.contours_overlay
        info.register_cc = build.register_cc
        info.title_thumb_px, info.title_contrast = build.title_thumb_px, build.title_contrast
    return info


def text_options(run: CoverRun | CoverSetup) -> CoverTextOptions:
    """Opcje napisów przodu z tego uruchomienia (FR-31), do porównania przy następnym."""
    return CoverTextOptions(
        subtitle_mode=run.subtitle_mode,
        badge_label=run.badge_label,
        badge_shape=run.badge_shape,
        badge_corner=run.badge_corner,
        title_color=run.title_color,
        title_halo=run.title_halo,
        badge_fill=run.badge_fill,
        badge_text=run.badge_text,
        title_style=run.title_style,
        tagline=run.tagline,
    )


def _saved_options(info: CoverInfo) -> CoverTextOptions:
    """Opcje napisów poprzedniej okładki; okładka sprzed FR-31 miała podtytuł, a sprzed #135
    kolory tytułu z ustawień."""
    if info.text_options is not None:
        return info.text_options
    source = "config" if info.title_colors is None else info.title_colors.source
    return CoverTextOptions(title_color="palette" if source == "palette" else "config")


def _title_layout_info(build: CoverBuild) -> CoverTitleLayout | None:
    layout = build.title_layout
    if layout is None:
        return None
    return CoverTitleLayout(
        style=layout.style,
        before=layout.parts.before,
        phrase=layout.parts.phrase,
        after=layout.parts.after,
        position=layout.position,
        fill_rgb=layout.fill,
        text_rgb=layout.text,
    )


def _age_badge_info(run: CoverRun, build: CoverBuild) -> CoverAgeBadge | None:
    badge = build.age_badge
    if badge is None:
        return None
    return CoverAgeBadge(
        label=run.badge_label,
        shape=badge.shape,
        corner=badge.corner,
        lines=list(badge.lines),
        fill_rgb=badge.fill,
        text_rgb=badge.text,
        fill_source=badge.fill_source,
        contrast=badge.contrast,
        background_delta_e=badge.background_delta_e,
        thumb_px=badge.thumb_px,
        seed=badge.seed,
    )


def _title_colors_info(build: CoverBuild) -> CoverTitleColors | None:
    colors = build.title_colors
    if colors is None:
        return None
    return CoverTitleColors(
        title=colors.title,
        subtitle=colors.subtitle,
        source=colors.source,
        title_delta_e=colors.title_delta_e,
        title_share=colors.title_share,
    )


def _spine_band_info(run: CoverRun, build: CoverBuild) -> CoverSpineBandInfo | None:
    band = build.spine_band
    if band is None:
        return None
    overlap = run.config.settings.cover.spine_band.overlap_in
    return CoverSpineBandInfo(
        rgb=band.rgb,
        source=band.source,
        share=band.share,
        delta_e=band.delta_e,
        print_delta_e=band.print_delta_e,
        width_in=round(run.geometry.spine_in + 2 * overlap, 6),
        overlap_in=overlap,
        text_contrast=build.spine_contrast,
    )


def _back_info(
    target: Path, painter: BackPainter | None, build: CoverBuild | None
) -> CoverBackInfo | None:
    if painter is None:
        return None
    scene = painter.scene
    return CoverBackInfo(
        painted=build.back_painted if build is not None else False,
        provider=painter.provider.name,
        model=painter.provider.model,
        quality=painter.quality,
        aspect=painter.aspect,
        mode=painter.mode,
        overlap_px=painter.overlap_px,
        prompt=painter.prompt,
        attempts=painter.attempts,
        chosen_attempt=painter.chosen,
        raw_files=[p.relative_to(target).as_posix() for p in painter.raw_files],
        errors=painter.errors,
        usage=painter.usage,
        scene=CoverSceneInfo(
            horizon=scene.horizon,
            band_colors=scene.band_colors,
            background=scene.background,
            usage=scene.usage,
        )
        if scene is not None
        else None,
        scene_error=painter.scene_error,
        edge_colors=painter.edge_colors,
        seams=[
            CoverSeamInfo(
                max_delta_e=s.max_delta_e,
                horizon_front=s.horizon_front,
                horizon_back=s.horizon_back,
                align_shift=s.align_shift,
                register_cc=s.register_cc,
                passed=s.passed,
            )
            for s in painter.seams
        ],
        seam_passed=any(s.passed for s in painter.seams) if painter.seams else None,
    )


# --- Okładka z zapisanych grafik (FR-29) ---------------------------------------------------------


def saved_cover_problem(source: Path, manifest: Manifest, geometry: CoverGeometry) -> str | None:
    """Dlaczego okładki oryginału nie da się złożyć od nowa bez modelu; None: da się."""
    info = manifest.cover
    if info is None:
        return "oryginał nie ma okładki"
    if info.status == "failed":
        return "okładka oryginału się nie udała"
    if info.geometry.get("pages_in_book") != geometry.pages_in_book:
        return (
            f"okładka oryginału jest dla {info.geometry.get('pages_in_book')} stron, a książka "
            f"ma {geometry.pages_in_book}"
        )
    names = {page.name for page in manifest.pages}
    unknown = [n for n in (info.front_page, *info.thumbnails) if n not in names]
    if unknown:
        return f"w książce nie ma stron okładki: {', '.join(unknown)}"
    files = _saved_front_files(info) + _saved_back_files(info)
    if info.front is not None and info.front.colorized and not _saved_front_files(info):
        return "manifest oryginału nie ma grafik okładki z modelu"
    missing = [name for name in files if not (source / name).is_file()]
    return f"brak grafik okładki oryginału: {', '.join(missing)}" if missing else None


def _saved_front_files(info: CoverInfo) -> list[str]:
    return info.front.raw_files if info.front is not None and info.front.colorized else []


def _saved_back_files(info: CoverInfo) -> list[str]:
    """Użyta próba tyłu; numer próby jest w nazwie pliku (`back_try2.png`), bo próby zakończone
    błędem nie mają pliku."""
    back = info.back
    if back is None or not back.painted:
        return []
    name = f"{COVER_DIR}/{RAW_DIR}/back_try{back.chosen_attempt}.png"
    return [name] if back.chosen_attempt is not None else back.raw_files[-1:]


def saved_cover_setup(config: AppConfig, info: CoverInfo, converter: Converter) -> CoverSetup:
    """Ustawienia zapisanej okładki: te same opcje, bez modelu z wizją. Sprawdza czcionkę
    i profil CMYK, zanim krok wyda pieniądze na teksty."""
    front = info.front
    options = _saved_options(info)
    return cover_setup(
        config,
        color=front is not None and front.colorized,
        select_pages=False,
        qa=False,
        back_text=info.back_text,
        spine_band=info.spine_band is not None,
        quality=(front.quality if front is not None else None) or config.settings.image_quality,
        converter=converter,
        # Te same opcje napisów; kopia (FR-29) rysuje plakietkę w języku swojego rynku,
        # a tryb auto mierzy jej nowy podtytuł.
        title_color=options.title_color,
        subtitle_mode=options.subtitle_mode,
        badge_label=options.badge_label,
        badge_shape=options.badge_shape,
        badge_corner=options.badge_corner,
        title_halo=options.title_halo,
        badge_fill=options.badge_fill,
        badge_text=options.badge_text,
        title_style=options.title_style,
        tagline=options.tagline or "",
    )


def make_saved_cover(
    config: AppConfig,
    source: Path,
    info: CoverInfo,
    target: Path,
    writer: ManifestWriter,
    setup: CoverSetup,
    progress: Progress,
    vision: VisionProvider | None = None,
    costs: CostTracker | None = None,
) -> CoverResult:
    """Okładka książki `target` z grafik modelu okładki `info` z katalogu `source` (FR-29,
    a dla tej samej książki FR-31: nowe napisy na zapisanych grafikach).

    Program przechodzi tę samą drogę co przy nowej okładce, tylko „model” oddaje zapisane
    pliki, więc tytuł, podtytuł i grzbiet są rysowane od nowa, a nic nie kosztuje. Bez
    `vision` wynik QA zostaje z `info`, bo grafiki są te same; z nim (`setup.qa`) QA ocenia
    nową okładkę. `config` już dla rynku książki."""
    by_name = {page.name: page for page in writer.manifest.pages}
    geometry = cover_geometry(config, writer.manifest)
    pick = CoverPick(
        front=by_name[info.front_page],
        thumbs=[by_name[name] for name in info.thumbnails],
        selection=info.selection,
        available=writer.manifest.ok_pages,
        manual_front=True,
        manual_thumbs=True,
    )
    template = None if info.template is None else Path(info.template.file)
    run = cover_run(
        target,
        writer,
        config,
        geometry,
        setup,
        pick,
        None,
        vision,
        costs,
        progress,
        template if template is not None and template.is_file() else None,
        info.template,
    )
    run.saved = True
    settings = config.settings.cover
    raw_dir = target / COVER_DIR / RAW_DIR
    front, back = info.front, info.back
    front_files = _saved_front_files(info)
    if front is not None and front_files:
        run.colorizer = FrontColorizer(
            provider=SavedImages.of(front, [source / name for name in front_files]),
            quality=setup.quality,
            prompt="",
            settings=settings.model_copy(update={"max_retries": len(front_files) - 1}),
            raw_dir=raw_dir,
        )
    back_files = _saved_back_files(info)
    if back is not None and back_files:
        run.painter = BackPainter(
            provider=SavedImages.of(back, [source / name for name in back_files]),
            quality=back.quality or setup.quality,
            style=book_style(run.spec, config),
            theme=image_anchors(run.ideas.theme_anchors, run.spec.characters),
            settings=settings.model_copy(
                update={"max_retries": 0, "outpaint": back.mode == "outpaint"}
            ),
            geometry=geometry,
            raw_dir=raw_dir,
            choose_band=_band_chooser(geometry, config, setup) if setup.spine_band else None,
        )
    result = make_cover(run)
    cover = writer.manifest.cover
    if cover is None or cover.status == "failed":
        return result
    if cover.front is not None and front is not None:
        cover.front.prompt = front.prompt  # prompt, z którego grafika naprawdę powstała
    if cover.back is not None and back is not None:
        cover.back.prompt = back.prompt
    if vision is not None:
        writer.save()
        return result
    cover.status, cover.qa, cover.qa_error = info.status, info.qa, info.qa_error
    writer.save()
    if info.status == "qa_failed":
        warn(progress, ["QA odrzuciła poprzednią okładkę z tymi samymi grafikami"])
    return replace(result, status=info.status)


# --- Usługa dla CLI i UI ----------------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class CoverRequest(Request):
    """Z `values` liczą się `image_provider`, `log_level` i sekcja `cover` (strony, szablon,
    kolor, wybór stron, tekst na tyle, pas na grzbiecie, kolor tytułu, QA, jakość, limit
    kosztu). `force`: nowa okładka opublikowanej książki (FR-28)."""

    book: Path
    force: bool = False
    force_name: str = "--force"  # nazwa w komunikacie (UI: pole „Zmieniam mimo publikacji”)


@dataclass
class _Setup:
    config: AppConfig  # już dla rynku książki (czcionka tytułu, FR-19)
    writer: ManifestWriter
    section: CoverInput
    image_provider: str | None
    geometry: CoverGeometry
    pick: CoverPick
    setup: CoverSetup
    template: Path | None
    template_info: CoverTemplateInfo | None
    given: float | None  # limit podany w tym uruchomieniu (zostaje limitem książki)
    limit: float  # limit kosztu kroku (FR-10, #128)
    reuse: CoverInfo | None = None  # FR-31: nowe napisy na zapisanych grafikach tej okładki


def _setup(
    config: AppConfig, request: CoverRequest, progress: Progress, converter: Converter
) -> _Setup:
    """Kontrole bez wywołań API, wspólne dla kroku i planu."""
    resolved = request.resolve(config)
    if resolved.file is not None:
        progress.info(f"Plik parametrów książki: {resolved.file.path}")
    inp = resolved.input
    section = inp.cover or CoverInput()
    check_log_level(config, inp.log_level)
    book = request.book
    cover_page = None if section.page is None else str(section.page)
    thumbnails = None if section.thumbnails is None else ",".join(map(str, section.thumbnails))
    template = None if section.template is None else Path(section.template)
    writer = open_book(book)
    manifest = writer.manifest
    check_book_file(resolved, manifest, progress)
    given = given_limit(resolved, "cover")
    config = config.for_market(manifest.input.market)  # czcionka tytułu rynku (FR-19)
    settings = config.settings
    geometry = cover_geometry(config, manifest)
    previous = manifest.cover
    pages_in_book = geometry.pages_in_book
    if previous is not None and previous.geometry.get("pages_in_book") != pages_in_book:
        warn(
            progress,
            [
                f"poprzednia okładka była dla {previous.geometry.get('pages_in_book')} stron, "
                f"a książka ma {pages_in_book}: powstaje nowa"
            ],
        )
    metadata = load_book_ideas(book).book
    warn_published(progress, manifest, metadata)
    locked = cover_errors(
        manifest,
        metadata.title,
        metadata.subtitle,
        pages_in_book,
        force=request.force,
        force_name=request.force_name,
    )
    if locked:
        raise DataError(locked)
    pick = cover_pages(book, manifest, cover_page, thumbnails, settings.cover.thumbnails)
    template_info = cover_template(template, geometry, config) if template else None
    setup = cover_setup(
        config,
        section.color,
        section.select_pages,
        section.qa,
        section.back_text,
        section.spine_band,
        image_quality(config, section.image_quality),
        converter,
        manual=bool(cover_page and thumbnails),
        title_color=section.title_color,
        subtitle_mode=section.subtitle_mode,
        badge_label=section.badge_label,
        badge_shape=section.badge_shape,
        badge_corner=section.badge_corner,
        title_style=section.title_style,
        tagline=section.tagline,
        title_halo=section.title_halo,
        badge_fill=section.badge_fill,
        badge_text=section.badge_text,
    )
    spec = spec_from_manifest(manifest)
    problems = badge_problems(config, spec.market, spec.age, setup.subtitle_mode)
    if problems:
        raise DataError(problems)
    texts = cover_texts(book, setup.back_text) + "\n" + badge_text(config, spec, setup)
    texts += "\n" + (setup.tagline or "")
    check_glyphs(config, manifest.input.market, "cover", texts)
    reuse = _reusable(config, request.book, manifest, geometry, section, setup)
    if reuse is not None:
        pick = cover_pages(
            book, manifest, reuse.front_page, ",".join(reuse.thumbnails), settings.cover.thumbnails
        )
    if manifest.status != "completed":
        warn(
            progress,
            [f"książka nie jest gotowa (status {manifest.status}); okładka z gotowych stron"],
        )
    return _Setup(
        config,
        writer,
        section,
        inp.image_provider,
        geometry,
        pick,
        setup,
        template,
        template_info,
        given,
        book_limit(config, manifest, given, "cover"),
        reuse,
    )


def _reusable(
    config: AppConfig,
    book: Path,
    manifest: Manifest,
    geometry: CoverGeometry,
    section: CoverInput,
    setup: CoverSetup,
) -> CoverInfo | None:
    """Poprzednia okładka, gdy to uruchomienie zmienia jej opcje napisów (FR-31: tryb
    podtytułu, plakietka, kolor tytułu), a jej grafiki z modelu są aktualne: te same strony,
    jakość i prompt kolorowania przodu. Bez `--new-images`; None: grafiki powstają
    od nowa, jak przy każdym uruchomieniu bez zmiany napisów."""
    info = manifest.cover
    if section.new_images or info is None or info.front is None or not info.front.colorized:
        return None
    if text_options(setup) == _saved_options(info):
        return None
    if not setup.color or saved_cover_problem(book, manifest, geometry) is not None:
        return None
    front = info.front
    if front.quality != setup.quality:
        return None
    if section.page is not None and _page_name(manifest, section.page) != info.front_page:
        return None
    if section.thumbnails is not None:
        names = [_page_name(manifest, v) for v in section.thumbnails]
        if names != info.thumbnails:
            return None
    try:
        ideas = load_ideas(book)
    except BookError:
        return None
    scenes = {idea.id: idea.scene for idea in ideas.pages}
    front_page = next(p for p in manifest.pages if p.name == info.front_page)
    scene = scenes.get(front_page.idea_id or "")
    if front.prompt != color_prompt(spec_from_manifest(manifest), config, scene):
        return None
    return info


def _page_name(manifest: Manifest, value: str | int) -> str | None:
    found = find_page(manifest, str(value))
    return None if found is None else found.name


def cover_book(
    config: AppConfig,
    request: CoverRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
    converter: Converter = cmyk.converter_from,
) -> CoverResult:
    """Cała okładka pod blokadą książki. Błąd krytyczny dostawcy i limit kosztu to wyjątki
    po zapisaniu manifestu; nieudane kolorowanie albo odrzucenie przez QA to wynik
    z `complete` False."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    s = _setup(config, request, progress, converter)
    if s.reuse is not None:
        result = _redraw_cover(s, request, progress, factory, level)
        _published_note(s.writer.manifest, result, request, progress)
        return result
    settings = s.config.settings
    images: ImageProvider | None = None
    vision: VisionProvider | None = None
    try:
        if s.setup.color:
            images = factory.image(
                s.image_provider or settings.providers.image, settings.models.image
            )
        if s.setup.needs_vision:
            vision = factory.vision(settings.providers.vision, settings.models.vision)
    except ConfigError as e:
        raise DataError([str(e)]) from e
    manifest = s.writer.manifest
    models = [p.model for p in (images, vision) if p is not None]
    costs = cost_tracker(s.config, s.limit, models, manifest.cost_usd) if models else None
    prices = settings.api_pricing.models
    run = cover_run(
        request.book,
        s.writer,
        s.config,
        s.geometry,
        s.setup,
        s.pick,
        None if images is None else LoggedImageProvider(images, prices.get(images.model)),
        None if vision is None else LoggedVisionProvider(vision, prices.get(vision.model)),
        costs,
        progress,
        s.template,
        s.template_info,
    )
    with book_session(request.book, level):
        save_limit(s.config, s.writer, s.given, progress, "cover")
        with run_step(progress, StepTimer(), "cover", run.costs):
            result = make_cover(run)
        if result.fatal:
            raise ProviderFailedError(result.errors)
        if result.budget_exceeded:
            raise BudgetExceededError(result.errors)
    _published_note(manifest, result, request, progress)
    return result


def _published_note(
    manifest: Manifest, result: CoverResult, request: CoverRequest, progress: Progress
) -> None:
    if manifest.published is not None and result.pdf is not None:
        warn(
            progress,
            [
                f"nowa okładka opublikowanej książki (ASIN {manifest.published.asin}): wgraj "
                f"{result.pdf} do KDP, a potem zapisz ją: kdp-studio published {request.book} "
                f"--asin {manifest.published.asin}"
            ],
        )


def _reuse_setup(s: _Setup) -> CoverSetup:
    """Ustawienia okładki z zapisanych grafik: opcje grafik z poprzedniej okładki, napisy,
    tekst na tyle, pas na grzbiecie i QA z tego uruchomienia."""
    assert s.reuse is not None
    saved = saved_cover_setup(s.config, s.reuse, lambda _: s.setup.converter)
    return replace(
        saved,
        qa=s.setup.qa,
        back_text=s.setup.back_text,
        spine_band=s.setup.spine_band,
        title_color=s.setup.title_color,
        subtitle_mode=s.setup.subtitle_mode,
        badge_label=s.setup.badge_label,
        badge_shape=s.setup.badge_shape,
        badge_corner=s.setup.badge_corner,
        title_halo=s.setup.title_halo,
        badge_fill=s.setup.badge_fill,
        badge_text=s.setup.badge_text,
        title_style=s.setup.title_style,
        tagline=s.setup.tagline,
    )


def _redraw_plan(s: _Setup, request: CoverRequest) -> StepPlan:
    """Plan okładki z zapisanych grafik: najwyżej QA."""
    settings = s.config.settings
    vision = settings.models.vision if s.setup.qa else None
    limit = cost_limit(s.config, s.limit, [vision] if vision is not None else [])
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    items = cover_items(
        estimator,
        image=None,
        vision=vision,
        quality=s.setup.quality,
        select=False,
        qa=s.setup.qa,
        outpaint=settings.cover.outpaint,
        max_retries=settings.cover.max_retries,
    )
    thumbs = ", ".join(p.name for p in s.pick.thumbs)
    return StepPlan(
        step="cover",
        book=str(request.book),
        items=items,
        notes=[
            f"Strony: przód {s.pick.front.name}, miniatury {thumbs} (jak w poprzedniej okładce).",
            "Zmieniają się tylko napisy (tryb podtytułu, plakietka z wiekiem, kolor tytułu): "
            "okładka z zapisanych grafik, bez modelu obrazu. Nowe grafiki: --new-images.",
        ],
        book_cost_usd=s.writer.manifest.cost_usd,
        limit_usd=limit,
    )


def _redraw_cover(
    s: _Setup,
    request: CoverRequest,
    progress: Progress,
    factory: ProviderFactory,
    level: LogLevel,
) -> CoverResult:
    """FR-31: nowe napisy (tryb podtytułu, plakietka, kolor tytułu) na zapisanych grafikach
    modelu, bez modelu obrazu; model z wizją tylko do QA (`--qa`)."""
    assert s.reuse is not None
    settings = s.config.settings
    setup = _reuse_setup(s)
    vision: VisionProvider | None = None
    if setup.qa:
        try:
            vision = factory.vision(settings.providers.vision, settings.models.vision)
        except ConfigError as e:
            raise DataError([str(e)]) from e
    manifest = s.writer.manifest
    costs = None
    if vision is not None:
        costs = cost_tracker(s.config, s.limit, [vision.model], manifest.cost_usd)
        vision = LoggedVisionProvider(vision, settings.api_pricing.models.get(vision.model))
    progress.info(
        "Zmieniają się tylko napisy okładki: składam ją z zapisanych grafik (bez modelu "
        "obrazu; nowe grafiki: --new-images)."
    )
    with book_session(request.book, level):
        save_limit(s.config, s.writer, s.given, progress, "cover")
        with run_step(progress, StepTimer(), "cover", costs):
            result = make_saved_cover(
                s.config, request.book, s.reuse, request.book, s.writer, setup, progress,
                vision, costs,
            )  # fmt: skip
        if result.fatal:
            raise ProviderFailedError(result.errors)
        if result.budget_exceeded:
            raise BudgetExceededError(result.errors)
    return result


def cover_plan(
    config: AppConfig,
    request: CoverRequest,
    progress: Progress,
    converter: Converter = cmyk.converter_from,
) -> StepPlan:
    """Plan okładki (#90): te same kontrole co krok, bez wywołań API i bez zapisu. Okładka
    powstaje od nowa przy każdym uruchomieniu."""
    s = _setup(config, request, progress, converter)
    setup, pick = s.setup, s.pick
    settings = s.config.settings
    if s.reuse is not None:
        return _redraw_plan(s, request)
    image = settings.models.image if setup.color else None
    vision = settings.models.vision if setup.needs_vision else None
    limit = cost_limit(s.config, s.limit, [m for m in (image, vision) if m is not None])
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    items = cover_items(
        estimator,
        image=image,
        vision=vision,
        quality=setup.quality,
        select=setup.select,
        qa=setup.qa,
        outpaint=settings.cover.outpaint,
        max_retries=settings.cover.max_retries,
    )
    thumbs = ", ".join(p.name for p in pick.thumbs)
    pages = f"przód {pick.front.name}, miniatury {thumbs}"
    notes = [
        f"Strony: {pages}"
        + (" (wstępnie; ostateczne wybierze model z wizją)." if setup.select else ".")
    ]
    if not setup.color:
        notes.append("Bez koloru: szkic okładki bez modelu obrazu.")
    notes.append("Okładka powstaje od nowa: cover.pdf, podglądy i wpis w manifeście.")
    return StepPlan(
        step="cover",
        book=str(request.book),
        items=items,
        notes=notes,
        book_cost_usd=s.writer.manifest.cost_usd,
        limit_usd=limit,
    )
