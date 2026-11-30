"""Strony wstępne z grafiką (FR-14, FR-23): napisy i druk bez wywołań API.

Wspólne dla `finalize` i poleceń `belongs-to` i `front-matter`, które rysują grafikę modelem.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

from kdp_studio.config import AppConfig, FrontTexts
from kdp_studio.models import BookSpec
from kdp_studio.observability import format_duration, log_event
from kdp_studio.pipeline.belongs_to import FRONT_NAME, BelongsToRenderer
from kdp_studio.pipeline.book import front_needs_finalize, front_raw_path, postprocess_sha256
from kdp_studio.pipeline.front_matter import (
    INSTRUCTIONS_IDEA,
    INSTRUCTIONS_NAME,
    TITLE_IDEA,
    TITLE_NAME,
    FrontMatterError,
    InstructionsRenderer,
    TitleRenderer,
    front_texts,
)
from kdp_studio.pipeline.manifest import FinalInfo, FrontKind, ManifestWriter, sha256_bytes
from kdp_studio.pipeline.output import SVG_DIR
from kdp_studio.pipeline.postprocess import PageGeometry, PostprocessError
from kdp_studio.services.common import book_layout
from kdp_studio.services.errors import DataError
from kdp_studio.services.progress import Progress

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrontKindInfo:
    """Strona wstępna z grafiką (FR-14, FR-23): plik, opis w konsoli i polecenie ponowienia."""

    name: str
    label: str
    command: str
    idea: str
    box_label: str


FRONT_KINDS: dict[FrontKind, FrontKindInfo] = {
    "belongs_to": FrontKindInfo(
        FRONT_NAME, "Strona „This book belongs to…”", "belongs-to", "belongs_to", "pole na imię"
    ),
    "title": FrontKindInfo(
        TITLE_NAME, "Strona tytułowa", "front-matter", TITLE_IDEA, "pole na tytuł"
    ),
    "instructions": FrontKindInfo(
        INSTRUCTIONS_NAME, "Instrukcja", "front-matter", INSTRUCTIONS_IDEA, "pole na tekst"
    ),
}


def load_texts(config: AppConfig, market: str) -> FrontTexts:
    try:
        return front_texts(config, market)
    except FrontMatterError as e:
        raise DataError([str(e)]) from e


def front_renderer(
    config: AppConfig,
    spec: BookSpec,
    target: Path,
    kind: FrontKind = "belongs_to",
    title: str = "",
) -> BelongsToRenderer | TitleRenderer | InstructionsRenderer:
    """Renderer strony wstępnej; `config` już dla rynku książki (napis i czcionki, FR-19)."""
    config = config.for_market(spec.market)
    _, geometry = book_layout(config, spec)
    age = config.ages[spec.age]
    settings = config.settings
    if kind == "title":
        return TitleRenderer(
            book_dir=target,
            geometry=geometry,
            params=age.postprocess,
            settings=settings.title_page,
            font_path=settings.cover.title_font_path,
            title=title,
        )
    if kind == "instructions":
        return InstructionsRenderer(
            book_dir=target,
            geometry=geometry,
            params=age.postprocess,
            settings=settings.instructions,
            front=settings.front_matter,
            heading_font=settings.cover.title_font_path,
            texts=load_texts(config, spec.market).instructions,
        )
    return BelongsToRenderer(
        book_dir=target,
        geometry=geometry,
        params=age.postprocess,
        settings=settings.belongs_to_page,
        age=age.belongs_to,
    )


def font_sha(path: Path) -> str:
    return sha256_bytes(path.read_bytes() if path.is_file() else b"")


def front_params_sha256(
    config: AppConfig,
    spec: BookSpec,
    geometry: PageGeometry,
    layout: str | None,
    kind: FrontKind = "belongs_to",
    title: str = "",
) -> str:
    """Suma wszystkiego, co zmienia gotową stronę wstępną: obróbka, napisy, czcionki, układ."""
    config = config.for_market(spec.market)
    age = config.ages[spec.age]
    settings = config.settings
    if kind == "title":
        parts = [
            settings.title_page.model_dump_json(exclude={"composition", "max_retries"}),
            font_sha(settings.cover.title_font_path),
            title,
        ]
    elif kind == "instructions":
        parts = [
            settings.instructions.model_dump_json(exclude={"composition", "max_retries"}),
            settings.front_matter.model_dump_json(),
            font_sha(settings.cover.title_font_path),
            font_sha(settings.front_matter.text_font_path),
            json.dumps(load_texts(config, spec.market).instructions, sort_keys=True),
        ]
    else:
        belongs = settings.belongs_to_page
        parts = [
            age.belongs_to.model_dump_json(),
            belongs.model_dump_json(exclude={"composition", "max_retries"}),
            font_sha(belongs.font_path),
        ]
    parts.insert(0, age.postprocess.model_dump_json())
    return postprocess_sha256("|".join(parts), geometry) + f"|{layout}"


def finalize_front(
    config: AppConfig,
    spec: BookSpec,
    writer: ManifestWriter,
    target: Path,
    geometry: PageGeometry,
    progress: Progress,
    kind: FrontKind = "belongs_to",
    title: str = "",
) -> bool:
    """Gotowa strona wstępna z napisami (FR-14, FR-23); True, gdy była obrabiana."""
    info = FRONT_KINDS[kind]
    front = writer.front_page(kind)
    if front is None or front.layout is None:
        return False
    params_sha = front_params_sha256(config, spec, geometry, front.layout, kind, title)
    text_only = front.layout == "text_only"
    if text_only:  # strona 1 bez modelu: nie ma surowej grafiki
        final_now = front.final
        fresh = (
            front.status == "ok"
            and final_now is not None
            and final_now.postprocess_sha256 == params_sha
            and (target / f"{info.name}.png").is_file()
        )
        if fresh:
            return False
    elif front.raw_sha256 is None or not front_needs_finalize(target, front, params_sha, info.name):
        return False
    final = FinalInfo(raw_sha256=front.raw_sha256 or "", postprocess_sha256=params_sha)
    started = time.monotonic()
    error = None
    renderer = front_renderer(config, spec, target, kind, title)
    png: Path | None = None
    svg: Path | None = None
    try:
        if text_only:
            assert isinstance(renderer, TitleRenderer)
            png = renderer.render_text_only()
        else:
            files = renderer.render(front_raw_path(target, info.name), front.layout)
            png, svg = files.page, files.svg
    except PostprocessError as e:
        error = f"obróbka: {e}"
    writer.record_front_final(png=png, svg=svg, final=final, error=error, kind=kind)
    duration = time.monotonic() - started
    log_event(
        _log,
        logging.INFO,
        "front_final",
        name=info.name,
        layout=front.layout,
        status="ok" if error is None else "failed",
        duration_s=round(duration, 2),
        error=error,
    )
    result = "ok" if error is None else f"nieudana: {error}"
    layout = {"frame": "ramka", "fallback": "układ zapasowy", "text_only": "sam tytuł"}[
        front.layout
    ]
    progress.info(f"{info.name}: {result} ({layout}, {format_duration(duration)})")
    return True


def drop_front(writer: ManifestWriter, target: Path, kind: FrontKind) -> bool:
    """Usuwa stronę wstępną z książki (plik strony i wektory); surowa grafika zostaje."""
    info = FRONT_KINDS[kind]
    if writer.front_page(kind) is None:
        return False
    writer.set_front(None, kind)
    for path in (target / f"{info.name}.png", target / SVG_DIR / f"{info.name}.svg"):
        path.unlink(missing_ok=True)
    return True
