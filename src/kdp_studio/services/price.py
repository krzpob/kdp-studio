"""Usługa `price` (FR-16): koszt druku, cena minimalna i tantiemy z tabel KDP, bez API."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from kdp_studio.config import AppConfig
from kdp_studio.models import PAGES_MAX, PAGES_MIN, pages_in_book, pages_per_image
from kdp_studio.pipeline.book import spec_from_manifest
from kdp_studio.pipeline.manifest import ManifestWriter, PricingInfo
from kdp_studio.pipeline.pricing import (
    PRICE_NAME,
    MarketQuote,
    TrimClass,
    below_threshold_note,
    images_without_extra_cost,
    money,
    payback_copies,
    price_errors,
    printing_cost,
    quote,
    royalty_at,
    stale,
    trim_class,
)
from kdp_studio.services.common import Request, open_book
from kdp_studio.services.errors import DataError
from kdp_studio.services.progress import Progress, warn
from kdp_studio.validation import check_page_count

# Klucze, które opisują książkę sprzed generowania; gotowa ma je w manifeście.
_NEW_BOOK_KEYS = ("format", "pages", "single_sided", "instructions")


@dataclass(frozen=True, kw_only=True)
class PriceRequest(Request):
    """Cena gotowej książki (`book`) albo planowanej: wtedy z `values` liczą się `format`,
    `pages`, `single_sided` i `instructions`. `names` może też nazwać pole `price`."""

    book: Path | None = None
    # None: rynek książki, a bez niej `default_market`. Wielkość liter dowolna.
    markets: Sequence[str] | None = None
    price: Decimal | None = None  # cena netto do sprawdzenia, w walucie rynku

    @property
    def price_name(self) -> str:
        return self.names.get("price", PRICE_NAME)


@dataclass(frozen=True)
class Payback:
    """Po ilu egzemplarzach w cenie `price` zwróci się koszt generowania książki."""

    copies: int
    price: Decimal


@dataclass(frozen=True)
class MarketPrice:
    quote: MarketQuote
    name: str
    fixed_cost_max_pages: int  # do tylu stron koszt druku jest stały
    note: str | None  # ostrzeżenie o cenach tuż pod progiem 60%
    extra_images: int  # tyle grafik zmieści się jeszcze bez wzrostu kosztu druku
    next_image_cost: Decimal  # wzrost kosztu druku na grafikę powyżej kosztu stałego
    payback: Payback | None  # tylko gotowa książka i rynki w USD, bo koszt API jest w USD
    vat: bool  # Amazon dolicza VAT do podanych cen

    @property
    def fixed_cost(self) -> bool:
        return self.quote.pages_in_book <= self.fixed_cost_max_pages


@dataclass(frozen=True)
class PriceResult:
    images: int
    single_sided: bool
    book_cost_usd: float | None  # koszt generowania gotowej książki
    markets: list[MarketPrice]


@dataclass(frozen=True)
class _Book:
    """Dane do wyceny: z manifestu albo z żądania."""

    format: str
    images: int
    front: int
    single_sided: bool
    market: str
    cost_usd: float | None = None

    @property
    def pages(self) -> int:
        return pages_in_book(self.images, self.front, self.single_sided)


def parse_price(text: str, name: str = PRICE_NAME) -> Decimal:
    """Cena wpisana przez użytkownika, także z przecinkiem; `name` to nazwa pola."""
    try:
        price = Decimal(text.strip().replace(",", "."))
    except InvalidOperation:
        price = None
    if price is None or not price.is_finite() or price <= 0:
        raise DataError([f"{name}: '{text}' to nie jest cena (np. 9.99)"])
    return price


def check_price(config: AppConfig, request: PriceRequest, progress: Progress) -> PriceResult:
    """Ceny na każdym wybranym rynku. Nic nie zapisuje i nie bierze blokady książki."""
    if request.book is None:
        book = _planned_book(config, request, progress)
    else:
        book = _finished_book(config, request, request.book)
    keys = _market_keys(config, request.markets, book.market)
    trim = trim_class(config.formats[book.format].trim_in, config.markets.large_trim)
    if request.price is not None:
        errors: list[str] = []
        for key in keys:
            pricing = config.markets.pricing(key)
            cost = printing_cost(pricing, trim, book.pages)
            errors += price_errors(pricing, cost, request.price, key, request.price_name)
        if errors:
            raise DataError(errors)
    _warn_stale(config, progress)
    return PriceResult(
        images=book.images,
        single_sided=book.single_sided,
        book_cost_usd=book.cost_usd,
        markets=[_market_price(config, key, book, trim, request) for key in keys],
    )


def _finished_book(config: AppConfig, request: PriceRequest, target: Path) -> _Book:
    resolved = request.resolve(config)
    given = [resolved.source(key) for key in _NEW_BOOK_KEYS if resolved.given(key)]
    if given:
        raise DataError([f"{', '.join(given)}: dla gotowej książki liczba stron jest w manifeście"])
    manifest = open_book(target).manifest
    spec = spec_from_manifest(manifest)
    return _Book(
        format=spec.format,
        images=spec.pages,
        front=spec.front_matter_pages,
        single_sided=spec.single_sided,
        market=spec.market,
        cost_usd=manifest.cost_usd,
    )


def _planned_book(config: AppConfig, request: PriceRequest, progress: Progress) -> _Book:
    inp = request.resolve(config).input
    assert inp.format is not None and inp.pages is not None and inp.market is not None
    if inp.format not in config.formats:
        allowed = ", ".join(config.formats)
        raise DataError([f"--format: nieznany profil '{inp.format}'. Dozwolone: {allowed}"])
    if not PAGES_MIN <= inp.pages <= PAGES_MAX:
        raise DataError([f"--pages: liczba grafik musi być w zakresie {PAGES_MIN}–{PAGES_MAX}"])
    book = _Book(
        format=inp.format,
        images=inp.pages,
        front=4 if inp.instructions else 2,
        single_sided=bool(inp.single_sided),
        market=inp.market,
    )
    errors, warnings = check_page_count(book.images, book.front, book.single_sided, config)
    if errors:
        raise DataError(errors)
    warn(progress, warnings)
    return book


def _market_keys(config: AppConfig, markets: Sequence[str] | None, default: str) -> list[str]:
    if markets is None:
        return [default]
    keys = [part.strip().upper() for part in markets if part.strip()]
    unknown = [key for key in keys if key not in config.markets.markets]
    if unknown or not keys:
        given = ", ".join(unknown) or ",".join(markets)
        available = ", ".join(config.markets.markets)
        raise DataError([f"--market: nieznany rynek {given!r}. Dostępne: {available}"])
    return list(dict.fromkeys(keys))


def _warn_stale(config: AppConfig, progress: Progress) -> None:
    markets = config.markets
    if stale(markets.checked, date.today(), markets.stale_after_days):
        links = ", ".join(
            url for key, url in markets.sources.items() if key in ("printing_cost", "royalty")
        )
        warn(
            progress,
            [
                f"dane cenowe KDP w config/markets.yaml sprawdzono {markets.checked}, ponad "
                f"{markets.stale_after_days} dni temu; zaktualizuj je ze stron: {links}"
            ],
        )


def _market_price(
    config: AppConfig, key: str, book: _Book, trim: TrimClass, request: PriceRequest
) -> MarketPrice:
    pricing = config.markets.pricing(key)
    price = request.price
    result = quote(key, pricing, trim, book.pages, price, request.price_name)
    costs = pricing.printing_cost
    per_page = (costs.large if trim == "large" else costs.regular).per_page
    payback = None
    if book.cost_usd is not None and result.currency == "USD":
        basis = result.threshold_price if price is None else price
        royalty = royalty_at(pricing, result.cost, basis)
        copies = payback_copies(Decimal(str(book.cost_usd)), royalty)
        payback = None if copies is None else Payback(copies, basis)
    return MarketPrice(
        quote=result,
        name=config.markets.markets[key].name,
        fixed_cost_max_pages=costs.fixed_only_max_pages,
        note=below_threshold_note(pricing, result),
        extra_images=images_without_extra_cost(pricing, book.images, book.front, book.single_sided),
        next_image_cost=money(pages_per_image(book.single_sided) * per_page, result.currency),
        payback=payback,
        vat=pricing.vat,
    )


def record_pricing(config: AppConfig, writer: ManifestWriter, progress: Progress) -> None:
    """Po kroku 3: sekcja `pricing` manifestu i jedna linia dla rynku książki (FR-16)."""
    manifest = writer.manifest
    spec = spec_from_manifest(manifest)
    if spec.market not in config.markets.markets:
        return
    pricing = config.markets.pricing(spec.market)
    trim = trim_class(config.formats[spec.format].trim_in, config.markets.large_trim)
    result = quote(spec.market, pricing, trim, spec.pages_in_book)
    manifest.pricing = PricingInfo(
        market=spec.market,
        currency=result.currency,
        pages_in_book=result.pages_in_book,
        printing_cost=result.cost_display,
        min_price=result.min_price,
        threshold_price=result.threshold_price,
        royalty_at_threshold=result.threshold_royalty,
        checked=config.markets.checked,
    )
    writer.save()
    cur = result.currency
    progress.info(
        f"Cena ({config.markets.markets[spec.market].domain}): koszt druku "
        f"{result.cost_display} {cur}, cena minimalna {result.min_price} {cur}, tantiema przy "
        f"{result.threshold_price} {cur}: {result.threshold_royalty} {cur} (szacunek z tabel "
        f"KDP, więcej: kdp-studio price {writer.path.parent})."
    )
