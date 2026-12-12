"""Usługa `finalize` (FR-17 krok 3, FR-22, FR-23): gotowe strony i wnętrze, bez wywołań API."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import StepTimer, format_duration, log_event
from kdp_studio.pipeline.belongs_to import FRONT_NAME
from kdp_studio.pipeline.book import (
    front_needs_finalize,
    front_raw_path,
    never_generated,
    plan_finalize,
    postprocess_sha256,
    spec_from_manifest,
    user_edits,
)
from kdp_studio.pipeline.canva import CANVA_FILE, render_canva_md
from kdp_studio.pipeline.fonts import missing_chars
from kdp_studio.pipeline.front_matter import (
    COPYRIGHT_NAME,
    INSTRUCTIONS_NAME,
    TITLE_NAME,
    book_year,
    copyright_paragraphs,
    fallback_instructions_art,
    render_copyright,
)
from kdp_studio.pipeline.interior import INTERIOR_FILE, InteriorError, write_interior
from kdp_studio.pipeline.manifest import (
    AI_DISCLOSURE,
    BookStatus,
    CopyrightPage,
    FinalInfo,
    FrontPage,
    InteriorInfo,
    ManifestPage,
    ManifestWriter,
    protected_reminder,
    sha256_file,
    sha256_text,
)
from kdp_studio.pipeline.output import RAW_DIR, SVG_DIR, write_bytes_atomic
from kdp_studio.pipeline.postprocess import PageGeometry, PagePostprocessor, PostprocessError
from kdp_studio.pipeline.published import interior_reminder, sided_errors
from kdp_studio.services.common import (
    Request,
    book_layout,
    book_session,
    check_log_level,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.description import write_description
from kdp_studio.services.errors import DataError
from kdp_studio.services.front_pages import (
    drop_front,
    finalize_front,
    font_sha,
    front_params_sha256,
    load_texts,
)
from kdp_studio.services.price import record_pricing
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.published import warn_published
from kdp_studio.validation import check_page_count, plural

_log = logging.getLogger(__name__)


@dataclass(frozen=True, kw_only=True)
class FinalizeRequest(Request):
    """Z `values` liczą się `log_level` i `single_sided` (FR-22: nowy tryb druku książki).
    `force`: zmiana trybu druku opublikowanej książki (FR-28)."""

    book: Path
    force: bool = False


@dataclass(frozen=True)
class FinalizeResult:
    status: BookStatus
    pages_ok: int
    missing: list[str]  # strony bez gotowego pliku
    failed_front: list[str]  # strony wstępne bez gotowego pliku
    interior: InteriorInfo | None  # None: `interior.pdf` nie powstał

    @property
    def complete(self) -> bool:
        return not self.missing and not self.failed_front


def finalize_book(
    config: AppConfig, request: FinalizeRequest, progress: Progress
) -> FinalizeResult:
    """Cały krok 3 pod blokadą książki."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    # Tryb druku gotowej książki jest w manifeście; domyślny z settings.yaml go nie zmienia.
    single_sided = resolved.input.single_sided if resolved.given("single_sided") else None
    with book_session(request.book, level), run_step(progress, StepTimer(), "finalize"):
        return finalize_step(config, request.book, single_sided, progress, force=request.force)


def finalize_step(
    config: AppConfig,
    target: Path,
    single_sided: bool | None,
    progress: Progress,
    *,
    force: bool = False,
) -> FinalizeResult:
    """Gotowe strony z aktualnych surowych grafik, interior.pdf i canva.md (FR-17 krok 3).

    Bez blokady i pomiaru czasu: w `generate` to jeden z kroków pod wspólną blokadą.
    """
    writer = open_book(target)
    manifest = writer.manifest
    if manifest.status == "ideas_ready" or never_generated(manifest):
        raise DataError([f"brak surowych grafik: najpierw kdp-studio images {target}"])
    _set_sided(writer, config, single_sided, progress, force)
    ideas = load_book_ideas(target)
    warn_published(progress, manifest, ideas.book)
    for number, digest in user_edits(target, manifest):
        writer.mark_edited(number, digest)
        progress.info(f"{writer.page(number).name}: własna wersja surowej grafiki.")
        log_event(_log, logging.INFO, "user_edit", page=number)

    spec = spec_from_manifest(manifest)
    layout, geometry = book_layout(config, spec)
    manifest.layout = layout
    params = config.ages[spec.age].postprocess
    params_sha = postprocess_sha256(params.model_dump_json(), geometry)
    todo = plan_finalize(target, manifest, params_sha)
    progress.info(
        f"Strona {layout.page_px[0]}×{layout.page_px[1]} px ({layout.dpi} DPI), margines "
        f'{layout.margin_in:g}" z każdej strony (grzbiet KDP dla {layout.pages_in_book} '
        f'stron: {layout.gutter_in:g}").'
    )
    postprocessor = PagePostprocessor(book_dir=target, geometry=geometry, params=params)
    if todo:
        progress.info(f"Obrabiam {plural(len(todo), 'stronę', 'strony', 'stron')}…")
    with progress.track("Obróbka", len(todo)) as advance:
        for i, page in enumerate(todo, start=1):
            counter = f"[{i}/{len(todo)}]"
            _finalize_page(writer, postprocessor, target, page, params_sha, counter, progress)
            advance()
    if not todo:
        progress.info("Gotowe strony są aktualne, nic do obróbki.")
    _finalize_front_matter(config, spec, writer, target, geometry, ideas, progress)

    status = writer.update_status()
    _finalize_interior(config, writer, target, progress)
    reminder = interior_reminder(target, manifest)
    if reminder is not None:
        warn(progress, [reminder])
    write_description(config, writer, target, ideas.book, progress)
    _finalize_price(config, writer, progress)
    ok = len(manifest.ok_pages)
    log_event(_log, logging.INFO, "finalize_done", ok=ok, pages=len(manifest.pages), status=status)
    progress.info(
        f"Gotowe strony: {ok}/{len(manifest.pages)}. Do Canvy: {target}/page_*.png "
        f"(wektory: {target / SVG_DIR}, surowe: {target / RAW_DIR})"
    )
    progress.info(f"Manifest: {writer.path} (status: {status})")
    canva = target / CANVA_FILE
    write_bytes_atomic(canva, render_canva_md(manifest, ideas.book.title).encode("utf-8"))
    progress.info(f"Instrukcja składania w Canvie: {canva}")
    progress.info(f"Pamiętaj: {AI_DISCLOSURE}")
    if manifest.ideas.protected_terms:
        warn(progress, [protected_reminder(manifest.ideas.protected_terms)])
    missing = [p.name for p in manifest.pages if p.status != "ok"]
    if missing:
        warn(
            progress, [f"brakujące strony: {', '.join(missing)}; ponów: kdp-studio images {target}"]
        )
    failed_front = [p for p in manifest.front_matter.pages() if p.status != "ok"]
    for front_page in failed_front:
        command = "belongs-to" if front_page.name == FRONT_NAME else "front-matter"
        warn(progress, [f"brakuje strony {front_page.name}; ponów: kdp-studio {command} {target}"])
    front = writer.front
    if (
        front is not None
        and front.status == "ok"
        and front_needs_finalize(
            target, front, front_params_sha256(config, spec, geometry, front.layout)
        )
    ):
        warn(
            progress,
            [
                f"{FRONT_NAME} nie odpowiada obecnym ustawieniom (obróbka, napis albo czcionka); "
                f"odśwież ją bez nowej grafiki: kdp-studio belongs-to {target}"
            ],
        )
    cover = manifest.cover
    if cover is not None and cover.geometry.get("pages_in_book") != layout.pages_in_book:
        warn(
            progress,
            [
                f"okładka jest dla {cover.geometry.get('pages_in_book')} stron, a książka ma "
                f"{layout.pages_in_book}: grzbiet się zmienił, zrób ją ponownie: "
                f"kdp-studio cover {target}"
            ],
        )
    return FinalizeResult(
        status=status,
        pages_ok=ok,
        missing=missing,
        failed_front=[p.name for p in failed_front],
        interior=manifest.interior,
    )


def _set_sided(
    writer: ManifestWriter,
    config: AppConfig,
    single_sided: bool | None,
    progress: Progress,
    force: bool = False,
) -> None:
    """`finalize --single-sided/--double-sided` (FR-22): nowy tryb druku książki. Liczba stron
    musi się zmieścić w tabeli marginesów KDP (DataError); za mała to ostrzeżenie jak w FR-02.
    Opublikowana książka (FR-28) zmienia tryb tylko z `force`."""
    data = writer.manifest.input
    if single_sided is None or single_sided == data.single_sided:
        return
    errors, warnings = check_page_count(
        data.pages, data.front_matter_pages, single_sided, config, data.format
    )
    errors += sided_errors(writer.manifest, force=force)
    if errors:
        raise DataError(errors)
    warn(progress, warnings)
    if writer.manifest.published is not None:
        warn(
            progress,
            [
                "opublikowana książka zmienia liczbę stron: zrób nową okładkę "
                "(kdp-studio cover --force) i wgraj do KDP nowe wnętrze i okładkę"
            ],
        )
    data.single_sided = single_sided
    writer.save()
    progress.info(
        f"Tryb druku: {'jednostronny' if single_sided else 'dwustronny'}; strony, którym "
        "zmienił się margines od grzbietu, zostaną obrobione ponownie."
    )


def _finalize_page(
    writer: ManifestWriter,
    postprocessor: PagePostprocessor,
    target: Path,
    page: ManifestPage,
    params_sha: str,
    counter: str,
    progress: Progress,
) -> None:
    """Obróbka jednej strony z wpisem w manifeście, konsoli i logu."""
    assert page.raw_sha256 is not None
    final = FinalInfo(raw_sha256=page.raw_sha256, postprocess_sha256=params_sha)
    started = time.monotonic()
    error = None
    try:
        files = postprocessor.process(target / RAW_DIR / f"{page.name}.png", page.name)
    except PostprocessError as e:
        error = f"obróbka: {e}"
        writer.record_final(page.page, png=None, svg=None, final=final, error=error)
    else:
        writer.record_final(page.page, png=files.page, svg=files.svg, final=final, error=None)
    duration = time.monotonic() - started
    status = "ok" if error is None else "failed"
    log_event(
        _log,
        logging.INFO,
        "page_final",
        page=page.page,
        name=page.name,
        status=status,
        duration_s=round(duration, 2),
        error=error,
    )
    result = "ok" if error is None else f"nieudana: {error}"
    progress.info(f"{counter} {page.name}: {result} ({format_duration(duration)})")


def _finalize_front_matter(
    config: AppConfig,
    spec: BookSpec,
    writer: ManifestWriter,
    target: Path,
    geometry: PageGeometry,
    ideas: BookIdeas,
    progress: Progress,
) -> None:
    """Strony wstępne FR-23 w kroku 3, bez wywołań API: strona 1 (gdy nie było
    `front-matter`, sam tytuł), instrukcja (bez ilustracji z modelu: grafika zapasowa)
    i prawa autorskie. Książki sprzed FR-23 (bez właściciela praw) zostają bez zmian."""
    manifest = writer.manifest
    owner = manifest.input.copyright_owner
    if owner is None:
        return
    config = config.for_market(spec.market)
    title = ideas.book.title
    matter = manifest.front_matter
    if matter.title is None and matter.belongs_to is None:
        page = FrontPage(name=TITLE_NAME, provider="program", model="-", prompt="")
        page.layout = "text_only"
        writer.set_front(page, "title")
        progress.info(
            f"Strona 1 bez modelu: sam tytuł ({TITLE_NAME}.png). Stronę tytułową do "
            f"kolorowania albo „This book belongs to…” zrobi: kdp-studio front-matter {target}"
        )
    if matter.title is not None:
        finalize_front(config, spec, writer, target, geometry, progress, "title", title)
    if manifest.input.instructions:
        if matter.instructions is None:
            svg = config.settings.instructions.fallback_art_path
            try:
                raw = fallback_instructions_art(svg, front_raw_path(target, INSTRUCTIONS_NAME))
            except PostprocessError as e:
                raise DataError([f"instrukcja: {e}"]) from e
            page = FrontPage(name=INSTRUCTIONS_NAME, provider="program", model="-", prompt="")
            page.layout, page.fallback_source, page.status = "fallback", svg.name, "raw_ok"
            page.raw_sha256 = sha256_file(raw)
            writer.set_front(page, "instructions")
            progress.info(
                f"Instrukcja bez ilustracji z postacią z książki (grafika zapasowa {svg.name}); "
                f"ilustrację z modelu zrobi: kdp-studio front-matter {target}"
            )
        finalize_front(config, spec, writer, target, geometry, progress, "instructions", title)
    elif drop_front(writer, target, "instructions"):
        progress.info(f"Bez instrukcji: usunięto {INSTRUCTIONS_NAME}.png z książki.")
    _finalize_copyright(config, spec, writer, target, geometry, owner, progress)


def _finalize_copyright(
    config: AppConfig,
    spec: BookSpec,
    writer: ManifestWriter,
    target: Path,
    geometry: PageGeometry,
    owner: str,
    progress: Progress,
) -> None:
    """Strona praw autorskich (FR-23); zmiana tekstu, czcionki albo właściciela ją przelicza.
    Tekst, który się nie mieści, albo brak znaku w czcionce to DataError."""
    manifest = writer.manifest
    texts = load_texts(config, spec.market)
    variant = manifest.input.copyright
    year = book_year(manifest.created_at)
    paragraphs = copyright_paragraphs(texts, variant, year, owner)
    settings = config.settings.front_matter
    missing = missing_chars(settings.text_font_path, "".join(paragraphs))
    if missing:
        raise DataError(
            [
                f"czcionka {settings.text_font_path.name} (front_matter.text_font) nie ma znaków "
                f"„{missing}” z tekstu praw autorskich"
            ]
        )
    text_sha = sha256_text("\n".join(paragraphs))
    parts = [settings.model_dump_json(), font_sha(settings.text_font_path), text_sha]
    params = postprocess_sha256("|".join(parts), geometry)
    page = manifest.front_matter.copyright
    path = target / f"{COPYRIGHT_NAME}.png"
    unchanged = page is not None and page.final is not None
    if unchanged and page is not None and page.final is not None:
        unchanged = page.final.postprocess_sha256 == params
    if unchanged and page is not None and (page.status == "failed" or path.is_file()):
        return  # aktualna albo nieudana z tymi samymi danymi
    page = CopyrightPage(
        language=texts.language, variant=variant, owner=owner, year=year, text_sha256=text_sha
    )
    final = FinalInfo(raw_sha256="", postprocess_sha256=params)
    try:
        png = render_copyright(target, geometry, settings, paragraphs)
    except PostprocessError as e:
        writer.record_copyright(page, png=None, final=final, error=f"obróbka: {e}")
        raise DataError([f"prawa autorskie: {e}"]) from e
    writer.record_copyright(page, png=png, final=final, error=None)
    progress.info(f"{COPYRIGHT_NAME}: ok ({texts.language}, {variant})")


def _finalize_interior(
    config: AppConfig, writer: ManifestWriter, target: Path, progress: Progress
) -> None:
    """`interior.pdf` (FR-22) z gotowych stron; brak stron albo zły układ to ostrzeżenie,
    bez pliku (nieaktualny jest usuwany)."""
    manifest = writer.manifest
    if not config.settings.interior.pdf:
        return
    if manifest.input.copyright_owner is None:
        progress.info(
            f"{INTERIOR_FILE}: książka nie ma stron wstępnych FR-23; zrobi je "
            f"kdp-studio front-matter {target} --copyright-owner …"
        )
        return
    try:
        result = write_interior(target, manifest)
    except InteriorError as e:
        if manifest.interior is not None:
            manifest.interior = None
            writer.save()
        warn(progress, [f"{INTERIOR_FILE} nie powstał: {error}" for error in e.errors])
        log_event(_log, logging.WARNING, "interior_failed", errors=e.errors)
        return
    manifest.interior = result.info
    writer.save()
    info = result.info
    mode = "jednostronny" if info.single_sided else "dwustronny"
    state = "zapisano" if result.written else "aktualny"
    progress.info(
        f"Wnętrze do KDP: {target / INTERIOR_FILE} ({state}; "
        f"{plural(info.pages, 'strona', 'strony', 'stron')}, druk {mode})"
    )
    log_event(
        _log, logging.INFO, "interior_done", pages=info.pages, written=result.written, mode=mode
    )


def _finalize_price(config: AppConfig, writer: ManifestWriter, progress: Progress) -> None:
    """Cena na rynku książki (FR-16): liczy i zapisuje ją usługa `price`, tu jedna linia."""
    price = record_pricing(config, writer)
    if price is None:
        return
    cur = price.currency
    progress.info(
        f"Cena ({config.markets.markets[price.market].domain}): koszt druku "
        f"{price.printing_cost} {cur}, cena minimalna {price.min_price} {cur}, tantiema przy "
        f"{price.threshold_price} {cur}: {price.royalty_at_threshold} {cur} (szacunek z tabel "
        f"KDP, więcej: kdp-studio price {writer.path.parent})."
    )
