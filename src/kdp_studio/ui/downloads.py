"""Przyciski „Pobierz wnętrze (PDF)” i „Pobierz okładkę (PDF)” (FR-25, #156).

Czy plik jest gotowy, mówi usługa (`services/state.kdp_files()`); tu są tylko przyciski.
Plik jest czytany dopiero po kliknięciu (`data` jako funkcja), więc odświeżenie strony nie
ładuje kilkudziesięciu MB PDF-a, a kliknięcie nie odświeża strony (`on_click="ignore"`).

Grafiki A+ (#175): paczka ZIP ze wszystkimi i osobny przycisk pod każdą
(`services/state.aplus_files()`).
"""

from __future__ import annotations

import io
import zipfile
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Literal

import streamlit as st

from kdp_studio.services.state import AplusFiles, KdpFile, KdpFiles
from kdp_studio.ui.labels import plain

Kind = Literal["interior", "cover"]
LABELS: dict[Kind, str] = {"interior": "Pobierz wnętrze (PDF)", "cover": "Pobierz okładkę (PDF)"}
NAMES: dict[Kind, str] = {"interior": "Wnętrze", "cover": "Okładka"}


def download_key(prefix: str, kind: Kind) -> str:
    """Stały klucz przycisku (NFR-14): `interior_download`, `wizard_cover_download`, …"""
    return f"{prefix}{kind}_download"


def download_buttons(
    files: KdpFiles, prefix: str = "", kinds: tuple[Kind, ...] = ("interior", "cover")
) -> None:
    """Przyciski w jednym rzędzie, pod nimi powód nieaktywnego przycisku i ostrzeżenia.
    `prefix` rozróżnia klucze, gdy przyciski są w kilku miejscach strony."""
    chosen = {kind: files.interior if kind == "interior" else files.cover for kind in kinds}
    with st.container(horizontal=True, vertical_alignment="center"):
        for kind, file in chosen.items():
            _button(kind, file, download_key(prefix, kind))
    for kind, file in chosen.items():
        if file.blocked is not None:
            st.caption(plain(f"{NAMES[kind]}: {file.blocked}"))
        for line in file.warnings:
            st.warning(plain(f"{NAMES[kind]}: {line}"))


APLUS_ZIP_KEY = "aplus_zip_download"
APLUS_SINGLE_KEY = "aplus_single_files"


def aplus_file_key(path: Path) -> str:
    """Stały klucz przycisku grafiki (NFR-14): `aplus_02_header_fan_download`."""
    return f"aplus_{path.stem}_download"


def aplus_downloads(files: AplusFiles) -> None:
    """„Pobierz grafiki A+ (ZIP)” i rozwijana lista z przyciskiem pod każdą grafiką."""
    st.download_button(
        "Pobierz grafiki A+ (ZIP)",
        data=_zipper([file.path for file in files.files if file.path is not None]),
        file_name=files.archive_name,
        mime="application/zip",
        key=APLUS_ZIP_KEY,
        help=files.blocked,
        on_click="ignore",
        icon=":material/folder_zip:",
        disabled=not files.files,
    )
    if files.blocked is not None:
        st.caption(plain(f"Grafiki A+: {files.blocked}"))
    for line in files.warnings:
        st.warning(plain(f"Grafiki A+: {line}"))
    if not files.files:
        return
    single = st.expander("Pojedyncze grafiki", key=APLUS_SINGLE_KEY, on_change="rerun")
    if not single.open:
        return
    with single:
        grid = st.grid(min_column_width=260, border=True)
        for file in files.files:
            assert file.path is not None
            with grid.cell():
                st.image(str(file.path), caption=plain(file.path.name))
                st.download_button(
                    "Pobierz",
                    data=_reader(file.path),
                    file_name=file.file_name,
                    mime="image/png" if file.path.suffix == ".png" else "image/jpeg",
                    key=aplus_file_key(file.path),
                    on_click="ignore",
                    icon=":material/download:",
                )


def _zipper(paths: list[Path]) -> Callable[[], bytes]:
    def build() -> bytes:
        buffer = io.BytesIO()
        # Bez kompresji: JPG i PNG są już skompresowane.
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            for path in paths:
                archive.write(path, path.name)
        return buffer.getvalue()

    return build


def _button(kind: Kind, file: KdpFile, key: str) -> None:
    data: bytes | Callable[[], bytes] = b"" if file.path is None else _reader(file.path)
    st.download_button(
        LABELS[kind],
        data=data,
        file_name=file.file_name,
        mime="application/pdf",
        key=key,
        help=file.blocked,
        on_click="ignore",
        icon=":material/download:",
        disabled=file.path is None,
    )


def _reader(path: Path) -> Callable[[], bytes]:
    return partial(Path.read_bytes, path)
