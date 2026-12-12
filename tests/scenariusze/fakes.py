"""Fałszywi dostawcy scenariuszy (NFR-14): w pamięci testu albo w pliku dla innych procesów."""

from __future__ import annotations

import io
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from PIL import Image, ImageDraw

from kdp_studio.providers.base import ImageRequest, ImageResult
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider
from kdp_studio.providers.fake_file import calls_path
from tests.conftest import llm_ideas_response, market_copy_response

IMAGE_SIZE = (96, 128)
IMAGES_IN_FILE = 60  # z zapasem na książkę z 24 grafikami, strony wstępne i poprawki


def numbered_png(number: int, size: tuple[int, int]) -> bytes:
    """Ramka z zębami w miejscach jedynek z zapisu dwójkowego `number` (do 255).

    Zęby są połączone z ramką, bo osobne kwadraty usunęłoby odszumianie (FR-06), a gotowe
    strony byłyby takie same. Środek jest pusty, więc grafika nadaje się też na ramkę FR-14.
    """
    width, height = size
    image = Image.new("L", size, 255)
    draw = ImageDraw.Draw(image)
    draw.rectangle((4, 4, width - 5, height - 5), outline=0, width=3)
    for bit in range(8):
        if number >> bit & 1:
            x = 12 + 9 * bit
            draw.rectangle((x, 4, x + 5, 20), fill=0)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@dataclass
class NumberedImageProvider(FakeImageProvider):
    """Fałszywe grafiki, z których każda jest inna: widać, które strony są nowe."""

    count: int = 0
    _count_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def generate(self, req: ImageRequest) -> ImageResult:
        result = super().generate(req)
        with self._count_lock:
            self.count += 1
            number = self.count
        png = numbered_png(number, self.size)
        return ImageResult(png, result.width, result.height, result.usage)


class Fakes(Protocol):
    def calls(self) -> int:
        """Liczba wywołań wszystkich dostawców od początku scenariusza."""
        ...

    def answer(self, schema: str, response: dict[str, Any]) -> None:
        """Ustala odpowiedź modelu tekstu dla klasy schematu o tej nazwie."""
        ...


@dataclass
class MemoryFakes:
    """Dostawcy podmienieni w procesie testu."""

    text: FakeTextProvider
    images: FakeImageProvider

    def calls(self) -> int:
        return len(self.text.calls) + len(self.images.requests)

    def answer(self, schema: str, response: dict[str, Any]) -> None:
        self.text.routes[schema] = response


class FileFakes:
    """Dostawca `fake` z pliku: ten sam w teście, w UI i w procesie kroku."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir()
        self.path = directory / "odpowiedzi.json"
        images = [f"grafika_{number:02d}.png" for number in range(1, IMAGES_IN_FILE + 1)]
        for number, name in enumerate(images, start=1):
            (directory / name).write_bytes(numbered_png(number, IMAGE_SIZE))
        self._data: dict[str, Any] = {
            # Weryfikacja bez werdyktów zostawia wszystkie pomysły (FR-03a).
            "text": {
                "_LLMIdeas": llm_ideas_response(300),
                "_Review": {"verdicts": []},
                "_LLMMarketCopy": market_copy_response(),
            },
            "images": images,
        }
        self._save()

    def calls(self) -> int:
        path = calls_path(self.path)
        return len(path.read_text(encoding="utf-8").splitlines()) if path.is_file() else 0

    def answer(self, schema: str, response: dict[str, Any]) -> None:
        self._data["text"][schema] = response
        self._save()

    def _save(self) -> None:
        self.path.write_text(json.dumps(self._data), encoding="utf-8")
