"""Opis do KDP (FR-03): plik `description.html` po kroku 1 i po `finalize`."""

from __future__ import annotations

from pathlib import Path

from kdp_studio.config import AppConfig, FrontTexts
from kdp_studio.models import BookMetadata
from kdp_studio.pipeline.front_matter import FrontMatterError, front_texts
from kdp_studio.pipeline.listing import (
    DESCRIPTION_AIM_CHARS,
    DESCRIPTION_FILE,
    KDP_DESCRIPTION_MAX_CHARS,
    book_facts,
    render_description,
)
from kdp_studio.pipeline.manifest import DescriptionInfo, ManifestWriter, sha256_text
from kdp_studio.pipeline.output import write_bytes_atomic
from kdp_studio.services.progress import Progress, warn


def write_description(
    config: AppConfig,
    writer: ManifestWriter,
    target: Path,
    book: BookMetadata,
    progress: Progress,
) -> None:
    """Opis do KDP (FR-03) z części od modelu i faktów z manifestu: `description.html`.

    Fakty (liczba stron, tryb druku, strony wstępne) mogą się zmienić po kroku 1, dlatego
    `finalize` składa opis jeszcze raz. Bez tłumaczeń dla języka rynku opis nie ma faktów.
    """
    manifest = writer.manifest
    try:
        texts: FrontTexts | None = front_texts(config, manifest.input.market)
    except FrontMatterError:
        texts = None
        warn(progress, [f"opis bez listy faktów: brak tekstów dla rynku {manifest.input.market}"])
    text = render_description(book, book_facts(manifest, config), texts)
    path = target / DESCRIPTION_FILE
    write_bytes_atomic(path, text.encode("utf-8"))
    chars = len(text.strip())
    manifest.description = DescriptionInfo(
        chars=chars,
        sha256=sha256_text(text),
        language=None if texts is None else texts.language,
    )
    writer.save()
    progress.info(f"Opis do KDP: {path} ({chars} znaków ze znacznikami HTML)")
    if chars > KDP_DESCRIPTION_MAX_CHARS:
        warn(
            progress,
            [f"opis ma {chars} znaków, a KDP przyjmuje najwyżej {KDP_DESCRIPTION_MAX_CHARS}"],
        )
    elif chars > DESCRIPTION_AIM_CHARS:
        warn(
            progress,
            [
                f"opis ma {chars} znaków; kupujący czyta zwykle początek (cel: do "
                f"{DESCRIPTION_AIM_CHARS})"
            ],
        )
