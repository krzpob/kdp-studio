"""Przyciski „Pobierz wnętrze (PDF)” i „Pobierz okładkę (PDF)” (FR-25, #156).

Czy plik jest gotowy, mówi usługa (`services/state.kdp_files()`); tu są tylko przyciski.
Plik jest czytany dopiero po kliknięciu (`data` jako funkcja), więc odświeżenie strony nie
ładuje kilkudziesięciu MB PDF-a, a kliknięcie nie odświeża strony (`on_click="ignore"`).
"""

from __future__ import annotations

from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Literal

import streamlit as st

from kdp_studio.services.state import KdpFile, KdpFiles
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
