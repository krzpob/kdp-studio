"""Karta „Cena” (FR-16, FR-25, UI-3): `check_price()` w procesie UI, bo nic nie zapisuje."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext

import streamlit as st

from kdp_studio.pipeline.cost import format_usd
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.price import (
    MarketPrice,
    PriceRequest,
    PriceResult,
    check_price,
    parse_price,
)
from kdp_studio.services.state import BookState
from kdp_studio.ui.labels import plain, printing
from kdp_studio.validation import plural

MARKETS_KEY = "price_markets"
PRICE_KEY = "price_value"
PRICE_LABEL = "Twoja cena"


def market_key(market: str) -> str:
    """Klucz ramki z cenami na jednym rynku (NFR-14)."""
    return f"price_market_{market}"


class PageProgress:
    """Port `Progress` (D11) usługi wołanej w procesie UI: komunikaty od razu na stronie."""

    def step_started(self, step: str) -> None:
        pass

    def step_finished(self, step: str, duration_s: float, cost_usd: float | None) -> None:
        pass

    def track(self, label: str, total: int) -> AbstractContextManager[Callable[[], None]]:
        return nullcontext(lambda: None)  # te usługi trwają ułamek sekundy

    def info(self, message: str) -> None:
        st.info(plain(message))

    def warning(self, message: str) -> None:
        st.warning(plain(message))


def price_tab(state: BookState) -> None:
    try:
        config = read_config()
        markets = config.markets.markets
        left, right = st.columns([2, 1])
        chosen = left.multiselect(
            "Rynki",
            list(markets),
            format_func=lambda key: f"{key} ({markets[key].name})",
            key=MARKETS_KEY,
            placeholder=f"Rynek książki ({state.manifest.input.market})",
        )
        text = right.text_input(
            PRICE_LABEL,
            key=PRICE_KEY,
            placeholder="np. 9.99",
            help="Cena netto do sprawdzenia, w walucie każdego wybranego rynku.",
        )
        request = PriceRequest(
            book=state.path,
            names={"price": PRICE_LABEL},
            markets=chosen or None,
            price=parse_price(text, PRICE_LABEL) if text.strip() else None,
        )
        result = check_price(config, request, PageProgress())
    except AppError as e:
        for line in e.errors:
            st.error(plain(line))
        return
    for item in result.markets:
        with st.container(border=True, key=market_key(item.quote.market)):
            _market(result, item)
    source = plain(f"Szacunek z tabel KDP (sprawdzone {config.markets.checked}).")
    calculator = config.markets.sources.get("calculator")
    link = "kalkulator KDP" if calculator is None else f"[kalkulator KDP]({calculator})"
    st.caption(f"{source} Wiążący jest {link}.")


def _market(result: PriceResult, item: MarketPrice) -> None:
    quote = item.quote
    currency = quote.currency
    size = "duży format" if quote.trim == "large" else "format regularny"
    images = plural(result.images, "grafika", "grafiki", "grafik")
    pages = plural(quote.pages_in_book, "strona", "strony", "stron")
    st.markdown(f"**{plain(f'{item.name}, {currency}')}**")
    st.caption(plain(f"{images}, {pages} książki, druk {printing(result.single_sided)}, {size}"))
    cost, lowest = st.columns(2)
    fixed = " (koszt stały)" if item.fixed_cost else ""
    cost.metric(f"Koszt druku{fixed}", f"{quote.cost_display} {currency}")
    lowest.metric("Cena minimalna", f"{quote.min_price} {currency}")
    rows = [
        {
            "Cena": str(row.price),
            "Stawka": f"{row.rate * 100:.0f}%",
            "Tantiema": str(row.royalty),
            "Uwagi": row.label,
        }
        for row in quote.rows
    ]
    st.dataframe(rows, hide_index=True)
    if item.note:
        st.warning(plain(item.note))
    for line in _notes(result, item):
        st.markdown(plain(line))


def _notes(result: PriceResult, item: MarketPrice) -> list[str]:
    currency = item.quote.currency
    limit = item.fixed_cost_max_pages
    if item.extra_images:
        images = plural(item.extra_images, "grafika", "grafiki", "grafik")
        lines = [
            f"Bez wzrostu kosztu druku zmieści się jeszcze {images} (koszt stały do {limit} stron)."
        ]
    else:
        lines = [
            f"Każda kolejna grafika podniesie koszt druku o ok. {item.next_image_cost} "
            f"{currency} (koszt stały tylko do {limit} stron)."
        ]
    if item.payback is not None and result.book_cost_usd is not None:
        copies = plural(item.payback.copies, "egzemplarzu", "egzemplarzach", "egzemplarzach")
        lines.append(
            f"Koszt generowania książki ({format_usd(result.book_cost_usd)}) zwróci się po "
            f"{copies} przy cenie {item.payback.price} {currency}."
        )
    if item.vat:
        lines.append("Ceny netto: Amazon dolicza do nich VAT, więc klient zapłaci więcej.")
    return lines
