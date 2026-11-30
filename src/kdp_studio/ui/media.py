"""Pliki książki w postaci, którą pokaże przeglądarka (bez Streamlita)."""

from __future__ import annotations

import base64
import html
import io
import mimetypes
import re
from pathlib import Path

from PIL import Image

_IMG_SRC = re.compile(r'(<img\b[^>]*?\bsrc=")([^"]+)(")')


def thumbnail(path: Path, max_px: int) -> bytes:
    """PNG pomniejszony tak, żeby dłuższy bok miał najwyżej `max_px`."""
    with Image.open(path) as image:
        image.thumbnail((max_px, max_px))
        out = io.BytesIO()
        image.save(out, "PNG")
    return out.getvalue()


def inline_images(page: str, base_dir: Path) -> str:
    """Strona HTML z obrazami z `base_dir` wpisanymi jako `data:`.

    Ramka w Streamlicie nie ma adresu katalogu książki, więc ścieżki względne by nie działały.
    Adresy spoza `base_dir` i brakujące pliki zostają bez zmian.
    """
    root = base_dir.resolve()

    def replace(match: re.Match[str]) -> str:
        path = (root / html.unescape(match[2])).resolve()
        mime = mimetypes.guess_type(path.name)[0] or ""
        if not (path.is_relative_to(root) and path.is_file() and mime.startswith("image/")):
            return match[0]
        data = base64.b64encode(path.read_bytes()).decode("ascii")
        return f"{match[1]}data:{mime};base64,{data}{match[3]}"

    return _IMG_SRC.sub(replace, page)
