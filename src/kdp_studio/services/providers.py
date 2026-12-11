"""Dostawcy i limit kosztu dla usług z wywołaniami API (D11, FR-10).

Dostawców tworzy fabryka (`ProviderFactory`), domyślnie z rejestru. CLI podaje swoją, bo
jego testy podmieniają funkcje tworzące dostawców w module `cli`. Każdy dostawca powstaje przed
pierwszym wywołaniem API i jest opakowany w log (NFR-09). Limit kosztu jest wspólny dla usług
i planu (`--plan`): model bez ceny to błąd danych, zanim cokolwiek kosztuje.

Limit kosztu należy do książki (FR-10, #128): przy zakładaniu podany jawnie albo
`max_cost_usd` z `settings.yaml`, zapisany w `manifest.input.max_cost`, a każdy następny krok
bierze go z manifestu (`book_limit()`). Limit podany przy kroku istniejącej książki (flaga,
plik parametrów, pole w UI) zostaje jej nowym limitem (`save_limit()`).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from kdp_studio.book_input import Resolved
from kdp_studio.config import AppConfig, ConfigError
from kdp_studio.observability import (
    LoggedImageProvider,
    LoggedTextProvider,
    LoggedVisionProvider,
    log_event,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd, missing_prices
from kdp_studio.pipeline.manifest import Manifest, ManifestInput, ManifestWriter
from kdp_studio.providers.base import ImageProvider, TextProvider, VisionProvider
from kdp_studio.providers.registry import (
    create_image_provider,
    create_text_provider,
    create_vision_provider,
)
from kdp_studio.services.common import book_session, open_book
from kdp_studio.services.errors import BudgetExceededError, DataError
from kdp_studio.services.progress import Progress

_log = logging.getLogger(__name__)

# Sekcje parametrów z własnym `max_cost` (FR-20): limit kroku zamiast limitu książki.
LimitSection = Literal["front_matter", "belongs_to", "cover", "aplus"]
RAISE_LIMIT = (
    "podnieś go: --max-cost <kwota> przy kroku w CLI albo pole „Limit kosztu” na stronie "
    "książki w UI (nowy limit zostaje limitem książki)"
)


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
                f"książka kosztowała już {format_usd(spent_before)}, a jej limit kosztu to "
                f"{format_usd(limit)}; {RAISE_LIMIT}"
            ]
        )
    return CostTracker(config.settings.api_pricing, limit, spent_before=spent_before)


def spent_text(costs: CostTracker) -> str:
    """„wydano $X” albo, gdy książka miała koszty wcześniej, z podziałem na to uruchomienie."""
    if costs.spent_before <= 0:
        return f"wydano {format_usd(costs.spent)}"
    return f"książka: {format_usd(costs.total)}, w tym to uruchomienie {format_usd(costs.spent)}"


# --- Limit kosztu książki (FR-10, #128) -----------------------------------------------------------


def given_limit(resolved: Resolved, section: LimitSection | None = None) -> float | None:
    """Limit podany w tym uruchomieniu (flaga, plik parametrów, formularz UI), najpierw w sekcji
    kroku; None: obowiązuje limit z manifestu."""
    if section is not None and resolved.given(f"{section}.max_cost"):
        part = getattr(resolved.input, section)
        return None if part is None else part.max_cost
    return resolved.input.max_cost if resolved.given("max_cost") else None


def section_limit(inp: ManifestInput, section: LimitSection | None) -> float | None:
    """Własny limit sekcji, tylko podany jawnie przy zakładaniu książki. W manifestach sprzed
    #128 (`section_limits` False) sekcje mają kopię `max_cost_usd` z `settings.yaml`, więc
    się nie liczą."""
    if section is None or not inp.section_limits:
        return None
    part = getattr(inp, section)
    return None if part is None else part.max_cost


def book_limit(
    config: AppConfig,
    manifest: Manifest,
    given: float | None = None,
    section: LimitSection | None = None,
) -> float:
    """Limit kosztu kroku istniejącej książki: podany teraz, potem własny limit sekcji, potem
    `manifest.input.max_cost`; `max_cost_usd` z `settings.yaml` tylko dla książek bez niego
    (sprzed FR-20), bez zapisu do manifestu."""
    if given is not None:
        return given
    inp = manifest.input
    own = section_limit(inp, section)
    if own is not None:
        return own
    return config.settings.max_cost_usd if inp.max_cost is None else inp.max_cost


def save_limit(
    config: AppConfig,
    writer: ManifestWriter,
    given: float | None,
    progress: Progress,
    section: LimitSection | None = None,
) -> bool:
    """Limit podany przy kroku istniejącej książki zostaje jej limitem: zapis w manifeście
    (w sekcji, gdy ma własny limit), wpis `cost_limit_changed` w logu i informacja. Tylko pod
    blokadą książki. False: limit się nie zmienił."""
    if given is None:
        return False
    inp = writer.manifest.input
    own = section_limit(inp, section)
    old = own if own is not None else inp.max_cost
    if old == given:
        return False
    if own is not None and section is not None:
        part = getattr(inp, section)
        part.max_cost = given
        key = f"{section}.max_cost"
    else:
        inp.max_cost = given
        key = "max_cost"
    writer.save()
    log_event(_log, logging.INFO, "cost_limit_changed", key=key, old=old, new=given)
    before = (
        f"{format_usd(config.settings.max_cost_usd)} (settings.yaml)"
        if old is None
        else format_usd(old)
    )
    label = "limit książki" if key == "max_cost" else f"limit kroku ({key})"
    progress.info(f"Nowy {label}: {before} → {format_usd(given)}.")
    return True


def set_book_limit(config: AppConfig, book: Path, limit: float, progress: Progress) -> bool:
    """Nowy limit kosztu książki z pola „Limit kosztu” w UI: krótki zapis pod blokadą książki,
    w procesie strony (jak zapis pomysłów, UI-5). False: limit się nie zmienił."""
    if not limit > 0:
        raise DataError([f"limit kosztu musi być większy od 0 (podano {limit:g})"])
    with book_session(book, config.settings.log_level):
        return save_limit(config, open_book(book), limit, progress)
