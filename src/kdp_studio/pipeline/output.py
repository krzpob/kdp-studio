"""Katalog wyjściowy książki i zapis plików (FR-08, NFR-04)."""

from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from pathlib import Path

from pydantic import BaseModel

from kdp_studio.models import BookSpec

IDEAS_FILE = "ideas.json"
PROMPTS_FILE = "prompts.json"
RAW_DIR = "raw"
SVG_DIR = "svg"
REJECTED_DIR = "rejected"  # strony odrzucone przez QA (FR-07)
LOG_FILE = "kdp-studio.log"  # logi strukturalne (NFR-09)

# Litery, których NFKD nie rozkłada na literę bazową i znak diakrytyczny.
_TRANSLITERATE = str.maketrans({"ł": "l", "Ł": "L", "ß": "ss", "ø": "o", "Ø": "O"})


def _words(text: str) -> list[str]:
    """Słowa bez wielkości liter i znaków diakrytycznych: 'Kubuś-Puchatek!' -> kubus, puchatek.
    Wspólne składanie znaków nazw katalogów (FR-08) i chronionych nazw (FR-21)."""
    ascii_text = (
        unicodedata.normalize("NFKD", text.translate(_TRANSLITERATE))
        .encode("ascii", "ignore")
        .decode("ascii")
    )
    return re.findall(r"[a-z0-9]+", ascii_text.lower())


def slugify(text: str, fallback: str = "kolorowanka") -> str:
    """'Zwierzęta Leśne!' -> 'zwierzeta_lesne'."""
    return "_".join(_words(text)) or fallback


def name_key(text: str) -> str:
    """Tekst do dopasowania całych słów (FR-21): 'Kubusia Puchatka' -> 'kubusia puchatka'."""
    return " ".join(_words(text))


def book_dir(output_dir: Path, spec: BookSpec) -> Path:
    """`<output-dir>/<slug-tematu>_<age>_<style>_<format>/` (FR-08), z `_<rynek>` na końcu dla
    rynku innego niż US (FR-19): ta sama kolorowanka na inny rynek to osobna książka."""
    name = f"{slugify(spec.theme)}_{spec.age}_{spec.style}_{spec.format}"
    return output_dir / (name if spec.market == "US" else f"{name}_{spec.market.lower()}")


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Zapis przez plik tymczasowy i zmianę nazwy, żeby przerwanie nie zostawiło połowy pliku."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_json_atomic(path: Path, model: BaseModel) -> None:
    write_bytes_atomic(path, (model.model_dump_json(indent=2) + "\n").encode("utf-8"))


def page_name(page: int, total: int) -> str:
    """`page_07` albo `page_007`: numer dopełniony do długości największego numeru, min. 2 cyfry.

    Kolejność alfabetyczna = kolejność stron, więc paczka plików trafia do Canvy po kolei (FR-08).
    """
    return f"page_{page:0{max(2, len(str(total)))}d}"
