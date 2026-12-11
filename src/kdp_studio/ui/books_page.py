"""Lista książek, strona startowa UI (FR-25, UI-1): tylko odczyt, bez wywołań API. Link
prowadzi do formularza nowej książki (UI-6)."""

from __future__ import annotations

from collections.abc import Sequence

import streamlit as st

from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.listing import KDP_DESCRIPTION_MAX_CHARS
from kdp_studio.pipeline.manifest import Manifest, PageStatus
from kdp_studio.pipeline.output import slugify
from kdp_studio.services.state import BookSummary, book_list
from kdp_studio.ui.book_page import BOOK_PARAM, no_books
from kdp_studio.ui.labels import (
    APLUS_STATUS,
    BOOK_STATUS,
    COVER_STATUS,
    NOT_MADE,
    PUBLISHED,
    Label,
    badge,
    local_time,
    plain,
    printing,
)
from kdp_studio.ui.launch import UiArgs
from kdp_studio.validation import plural

STATUS_KEY = "books_status"
NEW_BOOK_KEY = "new_book_link"  # kontener linku do formularza (UI-6), bo link nie ma `key`
SORT_KEY = "books_sort"
PUBLISHED_KEY = "books_published"  # filtr FR-28: opublikowane / w przygotowaniu

BROKEN = "broken"  # filtr: książki bez manifestu, który da się odczytać
STATUS_LABELS: dict[str, Label] = {**BOOK_STATUS, BROKEN: ("red", "uszkodzony manifest")}
BY_CHANGE, BY_THEME, BY_COST = "Ostatnio zmienione", "Temat od A do Z", "Koszt od najwyższego"
ALL, ON_SALE, IN_PROGRESS = "Wszystkie", "Opublikowane", "W przygotowaniu"
PAGE_COUNTS: dict[PageStatus, str] = {
    "ok": "gotowe",
    "raw_ok": "surowe",
    "pending": "czekające",
    "failed": "nieudane",
}


def book_key(name: str) -> str:
    """Klucz pozycji listy (NFR-14): `st.page_link` nie ma własnego `key`."""
    return f"open_{name}"


@st.cache_resource
def _to_open(book: str | None) -> list[str]:
    """Książka z `kdp-studio ui <książka>`, do zabrania raz na uruchomienie UI. Nie raz na
    sesję, bo odświeżenie listy w przeglądarce zaczyna nową sesję."""
    return [] if book is None else [book]


def books_page(args: UiArgs, book: st.Page, new: st.Page) -> None:
    """Lista książek; `book` to strona książki, którą otwierają linki z listy, a `new`
    formularz nowej książki (UI-6)."""
    to_open = _to_open(args.book)
    if to_open:
        st.switch_page(book, query_params={BOOK_PARAM: to_open.pop()})
    st.title("Książki")
    with st.container(key=NEW_BOOK_KEY):
        st.page_link(new, label="Nowa książka", icon=":material/add_circle:")
    books = book_list(args.output_dir)
    if not books:
        no_books(args)
        return
    count = plural(len(books), "książka", "książki", "książek")
    st.caption(plain(f"{args.output_dir} · {count}"))
    shown = _filter_and_sort(books)
    if not shown:
        st.info("Żadna książka nie spełnia wybranych warunków.")
    for summary in shown:
        with st.container(border=True, key=book_key(summary.name)):
            _book(summary, book)


def _filter_and_sort(books: Sequence[BookSummary]) -> list[BookSummary]:
    """Wybrane książki. Wybór zostaje po powrocie ze strony książki (`persist_state`)."""
    left, middle, right = st.columns([2, 1, 1])
    statuses = left.multiselect(
        "Status",
        list(STATUS_LABELS),
        format_func=lambda status: STATUS_LABELS[status][1],
        key=STATUS_KEY,
        placeholder="Wszystkie",
        persist_state="session",
    )
    sale = middle.selectbox(
        "Publikacja", [ALL, ON_SALE, IN_PROGRESS], key=PUBLISHED_KEY, persist_state="session"
    )
    order = right.selectbox(
        "Kolejność", [BY_CHANGE, BY_THEME, BY_COST], key=SORT_KEY, persist_state="session"
    )
    readable = [(b, b.manifest) for b in books if b.manifest is not None]
    readable.sort(key=lambda pair: slugify(pair[1].input.theme))
    if order == BY_CHANGE:
        readable.sort(key=lambda pair: pair[1].updated_at, reverse=True)
    elif order == BY_COST:
        readable.sort(key=lambda pair: pair[1].cost_usd, reverse=True)
    # Uszkodzony manifest nie ma danych do sortowania, więc taka książka jest na końcu.
    ordered = [b for b, _ in readable] + [b for b in books if b.manifest is None]
    shown = [b for b in ordered if not statuses or _status(b) in statuses]
    if sale == ALL:
        return shown
    return [b for b in shown if _published(b) == (sale == ON_SALE)]


def _published(summary: BookSummary) -> bool:
    return summary.manifest is not None and summary.manifest.published is not None


def _status(summary: BookSummary) -> str:
    return BROKEN if summary.manifest is None else summary.manifest.status


def _book(summary: BookSummary, book: st.Page) -> None:
    manifest = summary.manifest
    title = summary.name if manifest is None else manifest.input.theme
    with st.container(horizontal=True, vertical_alignment="center"):
        st.page_link(
            book,
            label=f"**{plain(title)}**",
            icon=":material/menu_book:",
            query_params={BOOK_PARAM: summary.name},
        )
        badges = [badge(STATUS_LABELS[_status(summary)])]
        if _published(summary):
            badges.append(badge(PUBLISHED))
        if summary.busy:
            badges.append(badge(("orange", "trwa krok")))
        st.markdown(" ".join(badges))
    if manifest is None:
        for line in summary.errors:
            st.error(plain(line))
        return
    st.caption(plain(f"{summary.name} · zmieniona {local_time(manifest.updated_at)}"))
    grid = st.grid(min_column_width=190)
    for label, value in _details(manifest).items():
        with grid.cell():
            st.markdown(f":small[:gray[{label}]]  \n{value}")


def _details(manifest: Manifest) -> dict[str, str]:
    """Pola książki: etykieta i wartość w Markdownie."""
    inp = manifest.input
    statuses = [page.status for page in manifest.pages]
    pages = ", ".join(f"{label} {statuses.count(s)}" for s, label in PAGE_COUNTS.items())
    limit = "z settings.yaml" if inp.max_cost is None else format_usd(inp.max_cost)
    cover, aplus = manifest.cover, manifest.aplus
    description, pricing = manifest.description, manifest.pricing
    published = manifest.published
    sale = {}
    if published is not None:
        sale["W sprzedaży"] = plain(f"ASIN {published.asin}, od {published.date.isoformat()}")
    return {
        **sale,
        "Profil": plain(f"{inp.age}, {inp.style}, {inp.format}"),
        "Rynek i druk": plain(f"{inp.market}, {printing(inp.single_sided)}"),
        "Strony": plain(pages),
        "Koszt": plain(f"{format_usd(manifest.cost_usd)}, limit {limit}"),
        "Okładka": badge(NOT_MADE if cover is None else COVER_STATUS[cover.status]),
        "A+ Content": badge(NOT_MADE if aplus is None else APLUS_STATUS[aplus.status]),
        "Opis": badge(NOT_MADE)
        if description is None
        else plain(f"{description.chars} / {KDP_DESCRIPTION_MAX_CHARS} znaków"),
        "Cena": badge(("gray", "nie policzona (price albo finalize)"))
        if pricing is None
        else plain(
            f"od {pricing.min_price} {pricing.currency}, przy {pricing.threshold_price} "
            f"tantiema {pricing.royalty_at_threshold}"
        ),
    }
