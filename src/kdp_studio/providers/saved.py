"""Grafiki z plików zamiast z modelu (FR-29): okładka składana od nowa bez wywołań API."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from kdp_studio.providers.base import ImageRequest, ImageResult, ProviderError, png_dimensions


class _Origin(Protocol):
    """Część wpisu manifestu, która mówi, jaki model zrobił grafiki."""

    provider: str | None
    model: str | None
    aspect: str | None


@dataclass
class SavedImages:
    """`ImageProvider`, który na kolejne żądania oddaje kolejne zapisane pliki."""

    name: str
    model: str
    aspect: str
    files: list[Path]
    _next: int = field(default=0, init=False)

    @classmethod
    def of(cls, origin: _Origin, files: list[Path]) -> SavedImages:
        return cls(origin.provider or "-", origin.model or "-", origin.aspect or "1:1", files)

    def supported_aspects(self) -> list[str]:
        return [self.aspect]

    def generate(self, req: ImageRequest) -> ImageResult:
        if self._next >= len(self.files):
            raise ProviderError("nie ma więcej zapisanych grafik", fatal=False)
        path = self.files[self._next]
        self._next += 1
        try:
            data = path.read_bytes()
            width, height = png_dimensions(data)
        except (OSError, ValueError) as e:
            raise ProviderError(f"nie można odczytać {path}: {e}", fatal=False) from e
        return ImageResult(png_bytes=data, width=width, height=height)
