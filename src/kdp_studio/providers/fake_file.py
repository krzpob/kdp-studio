"""Fałszywi dostawcy z odpowiedziami z pliku, dla procesów uruchamianych w testach (NFR-14).

Test nie podmieni dostawcy w innym procesie (np. w kroku uruchomionym z UI, FR-25), więc ten
proces wybiera dostawcę `fake` z ustawień swojego katalogu konfiguracji. Plik z odpowiedziami
wskazuje `providers.fake_responses`; domyślna konfiguracja go nie ma i bez niego dostawca
`fake` nie działa.

Każde wywołanie to wiersz w pliku `calls_path()`. Z niego test liczy wywołania ze wszystkich
procesów, a dostawca obrazów wie, która grafika jest następna. Numeru grafiki pilnuje blokada
wątków, więc grafiki może naraz generować tylko jeden proces.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from kdp_studio.config import ConfigError, load_config, resolve_config_dir
from kdp_studio.providers.base import (
    ImageRequest,
    ImageResult,
    ProviderError,
    SchemaT,
    Usage,
    png_dimensions,
)
from kdp_studio.providers.fake import IMAGE_USAGE, TEXT_USAGE, VISION_USAGE

_lock = threading.Lock()


class FakeResponses(BaseModel):
    """Treść pliku z odpowiedziami (JSON). Ta sama odpowiedź wraca przy każdym wywołaniu."""

    model_config = ConfigDict(extra="forbid")

    text: dict[str, Any] = {}  # nazwa klasy schematu → odpowiedź
    vision: dict[str, Any] = {}
    images: list[str] = []  # kolejne grafiki PNG; ścieżki względem pliku z odpowiedziami


def calls_path(responses: Path) -> Path:
    """Plik z wywołaniami, jeden wiersz na wywołanie, obok pliku z odpowiedziami."""
    return responses.with_name(f"{responses.name}.calls")


class _FakeFileProvider:
    name = "fake"

    def __init__(self, model: str) -> None:
        self.model = model
        responses = load_config().settings.providers.fake_responses
        if responses is None:
            raise ConfigError(
                "dostawca fake jest tylko do testów i wymaga providers.fake_responses "
                "w settings.yaml"
            )
        self._path = resolve_config_dir() / responses  # ścieżka bezwzględna zostaje bez zmian
        self._read()  # zły plik to błąd konfiguracji, przed pierwszym wywołaniem

    def _read(self) -> FakeResponses:
        try:
            return FakeResponses.model_validate_json(self._path.read_bytes())
        except (OSError, ValidationError) as e:
            raise ConfigError(f"nie można odczytać {self._path}: {e}") from e

    def _record(self, kind: str) -> int:
        """Dopisuje wywołanie; zwraca jego numer wśród wywołań tego rodzaju, od 1."""
        path = calls_path(self._path)
        with _lock:
            with path.open("a", encoding="utf-8") as calls:
                calls.write(f"{json.dumps(kind)}\n")
            return path.read_text(encoding="utf-8").splitlines().count(json.dumps(kind))

    def _answer(
        self, kind: str, answers: dict[str, Any], schema: type[SchemaT], usage: Usage
    ) -> tuple[SchemaT, Usage]:
        self._record(kind)
        if schema.__name__ not in answers:
            raise ProviderError(f"fake: brak odpowiedzi {kind} {schema.__name__} w {self._path}")
        return schema.model_validate(answers[schema.__name__]), usage


class FileTextProvider(_FakeFileProvider):
    def complete_json(self, system: str, user: str, schema: type[SchemaT]) -> tuple[SchemaT, Usage]:
        return self._answer("text", self._read().text, schema, TEXT_USAGE)


class FileImageProvider(_FakeFileProvider):
    def supported_aspects(self) -> list[str]:
        return ["1:1", "3:4"]

    def generate(self, req: ImageRequest) -> ImageResult:
        images = self._read().images
        number = self._record("image")
        if number > len(images):
            raise ProviderError(f"fake: grafik w {self._path} jest {len(images)}, brak {number}.")
        png = (self._path.parent / images[number - 1]).read_bytes()
        width, height = png_dimensions(png)
        return ImageResult(png, width, height, IMAGE_USAGE)


class FileVisionProvider(_FakeFileProvider):
    def assess(
        self, image_png: bytes, instructions: str, schema: type[SchemaT]
    ) -> tuple[SchemaT, Usage]:
        return self._answer("vision", self._read().vision, schema, VISION_USAGE)
