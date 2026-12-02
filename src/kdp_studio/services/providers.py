"""Dostawcy i limit kosztu dla usług z wywołaniami API (D11, FR-10).

Dostawców tworzy fabryka (`ProviderFactory`), domyślnie z rejestru. CLI podaje swoją, bo
jego testy podmieniają funkcje tworzące dostawców w module `cli`. Każdy dostawca powstaje przed
pierwszym wywołaniem API i jest opakowany w log (NFR-09). Limit kosztu jest wspólny dla usług
i planu (`--plan`): model bez ceny to błąd danych, zanim cokolwiek kosztuje.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from kdp_studio.config import AppConfig, ConfigError
from kdp_studio.observability import LoggedImageProvider, LoggedTextProvider, LoggedVisionProvider
from kdp_studio.pipeline.cost import CostTracker, format_usd, missing_prices
from kdp_studio.providers.base import ImageProvider, TextProvider, VisionProvider
from kdp_studio.providers.registry import (
    create_image_provider,
    create_text_provider,
    create_vision_provider,
)
from kdp_studio.services.errors import BudgetExceededError, DataError


@dataclass(frozen=True)
class ProviderFactory:
    text: Callable[[str, str], TextProvider] = create_text_provider
    image: Callable[[str, str], ImageProvider] = create_image_provider
    vision: Callable[[str, str], VisionProvider] = create_vision_provider


REGISTRY = ProviderFactory()


def text_provider(config: AppConfig, factory: ProviderFactory = REGISTRY) -> TextProvider:
    settings = config.settings
    try:
        provider = factory.text(settings.providers.text, settings.models.text)
    except ConfigError as e:
        raise DataError([str(e)]) from e
    return LoggedTextProvider(provider, settings.api_pricing.models.get(provider.model))


def image_providers(
    config: AppConfig,
    fmt: str,
    image_provider: str | None,
    need_vision: bool,
    factory: ProviderFactory = REGISTRY,
) -> tuple[ImageProvider, VisionProvider | None]:
    """Model obrazu (i z wizją, gdy potrzebny), tworzone przed pierwszym wywołaniem API."""
    settings = config.settings
    aspect = config.formats[fmt].aspect
    vision: VisionProvider | None = None
    try:
        images = factory.image(image_provider or settings.providers.image, settings.models.image)
        if need_vision:
            vision = factory.vision(settings.providers.vision, settings.models.vision)
    except ConfigError as e:
        raise DataError([str(e)]) from e
    if aspect not in images.supported_aspects():
        raise DataError(
            [
                f"dostawca grafik '{images.name}' nie obsługuje proporcji {aspect} "
                f"formatu {fmt}. Obsługiwane: {', '.join(images.supported_aspects())}"
            ]
        )
    prices = settings.api_pricing.models
    logged = LoggedImageProvider(images, prices.get(images.model))
    return logged, None if vision is None else LoggedVisionProvider(
        vision, prices.get(vision.model)
    )


def models_of(*providers: TextProvider | ImageProvider | VisionProvider | None) -> list[str]:
    return [p.model for p in providers if p is not None]


def cost_limit(config: AppConfig, max_cost: float | None, models: Sequence[str]) -> float:
    """Limit kosztu książki (FR-10); model bez ceny w cenniku to błąd przed wywołaniem API."""
    settings = config.settings
    limit = settings.max_cost_usd if max_cost is None else max_cost
    if limit <= 0:
        raise DataError([f"--max-cost: musi być większy od 0 (podano {limit:g})"])
    missing = missing_prices(settings.api_pricing, list(models))
    if missing:
        raise DataError(
            [
                f"brak ceny modelu {', '.join(missing)} w config/settings.yaml "
                "(api_pricing.models): bez niej program nie pilnuje limitu kosztu (FR-10)"
            ]
        )
    return limit


def cost_tracker(
    config: AppConfig, max_cost: float | None, models: Sequence[str], spent_before: float = 0.0
) -> CostTracker:
    """Limit budżetu książki (FR-10). `spent_before`: koszt istniejącej książki z manifestu;
    jeśli już sięga limitu, krok nie startuje (BudgetExceededError), zanim cokolwiek wyda."""
    limit = cost_limit(config, max_cost, models)
    if spent_before >= limit:
        raise BudgetExceededError(
            [
                f"książka kosztowała już {format_usd(spent_before)}, a limit kosztu książki to "
                f"{format_usd(limit)} (--max-cost, max_cost_usd w settings.yaml); podnieś "
                "limit, żeby kontynuować"
            ]
        )
    return CostTracker(config.settings.api_pricing, limit, spent_before=spent_before)


def spent_text(costs: CostTracker) -> str:
    """„wydano $X” albo, gdy książka miała koszty wcześniej, z podziałem na to uruchomienie."""
    if costs.spent_before <= 0:
        return f"wydano {format_usd(costs.spent)}"
    return f"książka: {format_usd(costs.total)}, w tym to uruchomienie {format_usd(costs.spent)}"
