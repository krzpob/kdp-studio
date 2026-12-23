"""Kroki scenariuszy o książce (NFR-14). Wołają tylko `Driver`, nigdy CLI ani UI wprost.

Fixture'y kroków: `before` to stan z kroku „Zakładając”, sprzed akcji z „Kiedy”, `result` to
wynik ostatniej akcji, `redone_page` to strona generowana ponownie, `price` to sprawdzona cena,
`plan` to plan kroku przed płatnym przebiegiem.

Nieudane przygotowanie albo akcja pośrednia to RuntimeError, nie assert: `@planowane` przepuszcza
tylko AssertionError, więc nie ukryje takiego błędu.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest
from pytest_bdd import given, parsers, then, when

from kdp_studio.cli import ExitCode
from kdp_studio.pipeline.plan import CALL_LABELS
from tests.conftest import FAKE_IMAGE_COST
from tests.scenariusze.driver import (
    NEW_IDEA_SCENE,
    BookState,
    Driver,
    IdeasPlan,
    Plan,
    Price,
    Result,
)

# Słowa, którymi UI pokazuje kody wyjścia z §9.3 (docs/ui.md, „Wynik”).
OUTCOMES = {
    "gotowe": ExitCode.OK,
    "błąd danych": ExitCode.VALIDATION_ERROR,
    "częściowo": ExitCode.PARTIAL,
    "przekroczony limit kosztu": ExitCode.BUDGET_EXCEEDED,
    "błąd dostawcy": ExitCode.PROVIDER_ERROR,
}


CHARACTER_LOOK = "small red fox with a striped scarf"


@dataclass(frozen=True)
class Before:
    """Książka i liczba wywołań API sprzed akcji z „Kiedy”."""

    book: BookState
    api_calls: int


def _book(driver: Driver) -> BookState:
    state = driver.book_state()
    assert state is not None, "książka nie powstała"
    return state


def _require_ok(result: Result) -> None:
    if result.code != ExitCode.OK:
        raise RuntimeError(f"akcja nie powiodła się (kod {result.code}):\n{result.output}")


# --- Zakładając ----------------------------------------------------------------------------


@given(parsers.parse("mam gotową książkę z {pages:d} grafikami"), target_fixture="before")
def finished_book(driver: Driver, pages: int) -> Before:
    _require_ok(driver.new_book("Dinozaury", pages))
    return Before(_book(driver), driver.api_calls())


@given(
    parsers.parse("mam gotową książkę z {pages:d} grafikami i limitem {limit} USD"),
    target_fixture="before",
)
def finished_book_with_limit(driver: Driver, pages: int, limit: str) -> Before:
    _require_ok(driver.new_book("Dinozaury", pages, max_cost=limit))
    return Before(_book(driver), driver.api_calls())


@given("książka nie ma zapisanej ceny")
def book_without_price(driver: Driver) -> None:
    driver.forget_price()
    if _book(driver).saved_min_price is not None:
        raise RuntimeError("książka nadal ma zapisaną cenę")


@given("książka ma okładkę i A+ Content", target_fixture="before")
def book_with_cover_and_aplus(driver: Driver) -> Before:
    """Okładka bez koloru i A+ (jedno wywołanie modelu tekstu); `before` to stan po nich."""
    _require_ok(driver.make_cover(1))
    _require_ok(driver.make_aplus())
    return Before(_book(driver), driver.api_calls())


@given("książka ma okładkę", target_fixture="before")
def book_with_cover(driver: Driver) -> Before:
    """Okładka bez koloru ze stroną 1 na przodzie (bez API)."""
    _require_ok(driver.make_cover(1))
    return Before(_book(driver), driver.api_calls())


@given(parsers.parse("książka jest opublikowana z ASIN {asin}"), target_fixture="before")
def published_book(driver: Driver, asin: str) -> Before:
    _require_ok(driver.mark_published(asin))
    return Before(_book(driver), driver.api_calls())


@given(parsers.parse("zapas książki ma {count:d} dodatkowych pomysłów"), target_fixture="before")
def more_reserve(driver: Driver, count: int) -> Before:
    driver.add_reserve_ideas(count)
    return Before(_book(driver), driver.api_calls())


def own_scenes(count: int) -> list[str]:
    return [f"lisek niesie koszyk numer {i}" for i in range(1, count + 1)]


# --- Kiedy ---------------------------------------------------------------------------------


@when(
    parsers.re(r"tworzę książkę „(?P<theme>[^”]+)” z (?P<pages>\d+) grafikami"),
    converters={"pages": int},
    target_fixture="result",
)
def new_book(driver: Driver, theme: str, pages: int) -> Result:
    return driver.new_book(theme, pages)


@when(
    parsers.re(
        r"tworzę książkę „(?P<theme>[^”]+)” z (?P<pages>\d+) grafikami"
        r" i limitem (?P<limit>[\d.]+) USD"
    ),
    converters={"pages": int},
    target_fixture="result",
)
def new_book_with_limit(driver: Driver, theme: str, pages: int, limit: str) -> Result:
    return driver.new_book(theme, pages, max_cost=limit)


@when(
    parsers.re(r"tworzę książkę „(?P<theme>[^”]+)” z (?P<pages>\d+) grafikami w trybie ścisłym"),
    converters={"pages": int},
    target_fixture="result",
)
def new_book_strict(driver: Driver, theme: str, pages: int) -> Result:
    return driver.new_book(theme, pages, strict=True)


@when(
    parsers.re(r"tworzę książkę „(?P<theme>[^”]+)” z (?P<pages>\d+) własnych scen"),
    converters={"pages": int},
    target_fixture="result",
)
def new_book_from_scenes(driver: Driver, theme: str, pages: int) -> Result:
    return driver.new_book_from_scenes(theme, own_scenes(pages))


@when(
    parsers.re(
        r"tworzę książkę „(?P<theme>[^”]+)” z (?P<pages>\d+) grafikami"
        r" i bohaterem o imieniu „(?P<name>[^”]+)”"
    ),
    converters={"pages": int},
    target_fixture="result",
)
def new_book_with_character(driver: Driver, theme: str, pages: int, name: str) -> Result:
    return driver.new_book_with_character(theme, pages, name, CHARACTER_LOOK)


@when(parsers.parse("generuję ponownie stronę {page:d}"), target_fixture="redone_page")
def redo_page(driver: Driver, page: int) -> int:
    _require_ok(driver.redo_pages([page]))
    return page


@when(parsers.parse("próbuję wygenerować ponownie stronę {page:d}"), target_fixture="result")
def try_to_redo_page(driver: Driver, page: int) -> Result:
    return driver.redo_pages([page])


@when(
    parsers.re(r"sprawdzam plan ponownego generowania stron (?P<pages>\d+(?: i \d+)*)"),
    target_fixture="plan",
)
def plan_redo(driver: Driver, pages: str) -> Plan:
    return driver.plan_redo_pages([int(page) for page in pages.split(" i ")])


@when(parsers.parse("wymieniam pomysł strony {page:d}"))
def redo_idea(driver: Driver, page: int) -> None:
    _require_ok(driver.redo_ideas([page]))


@when(parsers.parse("sprawdzam plan wymiany pomysłu strony {page:d}"), target_fixture="ideas_plan")
def plan_redo_idea(driver: Driver, page: int) -> IdeasPlan:
    return driver.plan_redo_ideas([page])


@when(parsers.parse("zmieniam limit książki na {limit} USD"))
def change_limit(driver: Driver, limit: str) -> None:
    _require_ok(driver.change_limit(limit))


@when(parsers.parse("zmieniam tytuł książki na „{title}”"))
def rename_book(driver: Driver, title: str) -> None:
    _require_ok(driver.rename_book(title))


@when(
    parsers.re(r"dodaję (?P<count>\d+) stron(y)?"),
    converters={"count": int},
    target_fixture="result",
)
def add_pages(driver: Driver, count: int) -> Result:
    return driver.add_pages(count)


@when("kończę książkę z nowymi stronami", target_fixture="result")
def continue_book(driver: Driver) -> Result:
    return driver.continue_book()


@when("składam książkę", target_fixture="result")
def finish_book(driver: Driver) -> Result:
    return driver.finish_book()


@when(
    parsers.parse("robię okładkę bez koloru z przodem ze strony {page:d}"), target_fixture="result"
)
def make_cover(driver: Driver, page: int) -> Result:
    return driver.make_cover(page)


@when(
    parsers.parse("mimo publikacji robię okładkę bez koloru z przodem ze strony {page:d}"),
    target_fixture="result",
)
def make_cover_anyway(driver: Driver, page: int) -> Result:
    return driver.make_cover(page, force=True)


@when(parsers.parse("oznaczam książkę jako opublikowaną z ASIN {asin}"), target_fixture="result")
def mark_published(driver: Driver, asin: str) -> Result:
    return driver.mark_published(asin)


@when(parsers.parse("robię kopię książki na rynek {market}"), target_fixture="result")
def market_copy(driver: Driver, market: str) -> Result:
    return driver.market_copy(market)


@when("proszę o nowe słowa kluczowe", target_fixture="result")
def new_keywords(driver: Driver) -> Result:
    return driver.new_keywords()


@when(parsers.parse("zmieniam nagłówek A+ na „{headline}”"))
def edit_aplus_headline(driver: Driver, headline: str) -> None:
    _require_ok(driver.edit_aplus_headline(headline))


@when(parsers.parse("robię A+ Content w układzie „{layout}”"), target_fixture="result")
def make_aplus_in_layout(driver: Driver, layout: str) -> Result:
    result = driver.make_aplus(layout)
    _require_ok(result)
    return result


@when("robię A+ Content jeszcze raz", target_fixture="result")
def make_aplus_again(driver: Driver) -> Result:
    return driver.make_aplus()


@when(parsers.parse("sprawdzam cenę książki na rynku {market}"), target_fixture="price")
def check_price(driver: Driver, market: str) -> Price:
    return driver.book_price(market)


# --- Wtedy ---------------------------------------------------------------------------------


@then(parsers.parse("wynik to „{outcome}”"))
def outcome_is(result: Result, outcome: str) -> None:
    assert result.code == OUTCOMES[outcome], result.output


@then(parsers.parse("komunikat wymienia „{text}”"))
def message_mentions(result: Result, text: str) -> None:
    assert text in result.output


@then(parsers.re(r"wszystkie (?P<count>\d+) stron(y)? są gotowe"), converters={"count": int})
def all_pages_ready(driver: Driver, count: int) -> None:
    book = _book(driver)
    assert book.status == "completed"
    assert [page.status for page in book.pages.values()] == ["ok"] * count
    assert all(page.final for page in book.pages.values())


@then(parsers.re(r"plik wnętrza ma (?P<count>\d+) stron(y)?"), converters={"count": int})
def interior_has_pages(driver: Driver, count: int) -> None:
    assert _book(driver).interior_pages == count


@then("każda strona pokazuje kolejną własną scenę")
def pages_follow_own_scenes(driver: Driver) -> None:
    pages = _book(driver).pages
    for number, scene in enumerate(own_scenes(len(pages)), start=1):
        assert f"{scene}." in pages[number].prompt


@then("opis każdej grafiki podaje wygląd bohatera")
def prompts_have_the_look(driver: Driver) -> None:
    assert all(CHARACTER_LOOK in page.prompt for page in _book(driver).pages.values())


@then(parsers.parse("opis żadnej grafiki nie zawiera imienia „{name}”"))
def prompts_have_no_name(driver: Driver, name: str) -> None:
    assert not any(name in page.prompt for page in _book(driver).pages.values())


@then(
    parsers.re(
        r"książka ma (?P<total>\d+) grafik(i)?, z czego (?P<new>\d+) ostatni(e|ch) czek(a|ają) "
        r"na grafikę"
    ),
    converters={"total": int, "new": int},
)
def pages_added(driver: Driver, before: Before, total: int, new: int) -> None:
    pages = _book(driver).pages
    assert sorted(pages) == list(range(1, total + 1))
    old = total - new
    assert [pages[n].status for n in range(old + 1, total + 1)] == ["pending"] * new
    assert all(pages[n].raw is None for n in range(old + 1, total + 1))
    assert {n: pages[n] for n in range(1, old + 1)} == before.book.pages  # stare bez zmian


@then("nie ma pliku wnętrza")
def no_interior(driver: Driver) -> None:
    assert _book(driver).interior_pages is None


@then(parsers.parse("strona {page:d} ma nową grafikę"))
def page_is_new(driver: Driver, before: Before, page: int) -> None:
    old, new = before.book.pages[page], _book(driver).pages[page]
    assert new.raw is not None and new.raw != old.raw
    assert new.final is not None and new.final != old.final


@then(parsers.parse("strona {page:d} ma nową grafikę z nowego pomysłu"))
def page_has_new_idea(driver: Driver, before: Before, page: int) -> None:
    page_is_new(driver, before, page)
    assert f"Scene: {NEW_IDEA_SCENE}." in _book(driver).pages[page].prompt


@then("pozostałe strony są bez zmian")
def other_pages_unchanged(driver: Driver, before: Before, redone_page: int) -> None:
    def others(book: BookState) -> dict[int, object]:
        return {number: page for number, page in book.pages.items() if number != redone_page}

    assert others(_book(driver)) == others(before.book)


@then("książka jest bez zmian, a próba nic nie kosztowała")
def nothing_changed(driver: Driver, before: Before) -> None:
    assert driver.api_calls() == before.api_calls
    assert _book(driver) == before.book


@then(parsers.re(r"plan wymienia strony (?P<pages>\d+(?: i \d+)*)"))
def plan_lists_pages(plan: Plan, pages: str) -> None:
    assert plan.pages == [int(page) for page in pages.split(" i ")]


@then(parsers.parse("plan liczy limit książki {limit} USD"))
def plan_has_limit(plan: Plan, limit: str) -> None:
    assert plan.limit_usd == pytest.approx(float(limit))


@then("plan szacuje koszt na dwie grafiki")
def plan_costs_two_images(plan: Plan) -> None:
    assert plan.unit_cost_usd > 0
    # UI pokazuje kwoty w centach, więc suma może się różnić o zaokrąglenie.
    assert plan.cost_usd == pytest.approx(2 * plan.unit_cost_usd, abs=0.01)


@then("koszt książki wzrósł o koszt jednej grafiki")
def cost_grew_by_one_image(driver: Driver, before: Before) -> None:
    growth = _book(driver).cost_usd - before.book.cost_usd
    assert growth == pytest.approx(FAKE_IMAGE_COST)


@then("książka ma zapisane zatrzymanie na limicie kosztu")
def stopped_at_budget(driver: Driver) -> None:
    book = _book(driver)
    assert book.status == "budget_exceeded"
    assert book.error is not None and "przekroczony limit kosztu" in book.error


@then("część stron ma grafikę, a reszta na nią czeka")
def some_pages_pending(driver: Driver) -> None:
    pages = _book(driver).pages.values()
    assert {page.status for page in pages} == {"raw_ok", "pending"}
    assert all((page.raw is not None) == (page.status == "raw_ok") for page in pages)


@then("nie było żadnych wywołań API")
def no_api_calls(driver: Driver) -> None:
    assert driver.api_calls() == 0


@then("książka nie powstała")
def no_book(driver: Driver) -> None:
    assert driver.book_state() is None


@then(parsers.parse("koszt druku to {amount} {currency:w}"))
def printing_cost_is(price: Price, amount: str, currency: str) -> None:
    assert (price.printing_cost, price.currency) == (Decimal(amount), currency)


@then(parsers.parse("cena minimalna to {amount} {currency:w}"))
def min_price_is(price: Price, amount: str, currency: str) -> None:
    assert (price.min_price, price.currency) == (Decimal(amount), currency)


@then(parsers.parse("książka ma zapisaną cenę minimalną {amount} {currency:w}"))
def saved_min_price_is(driver: Driver, price: Price, amount: str, currency: str) -> None:
    saved = _book(driver).saved_min_price
    assert (saved, price.currency) == (Decimal(amount), currency)


@then("sprawdzenie nic nie kosztowało")
def check_was_free(driver: Driver, before: Before) -> None:
    assert driver.api_calls() == before.api_calls
    assert _book(driver).cost_usd == before.book.cost_usd


@then(parsers.parse("plan wymienia pomysł strony {page:d}"))
def ideas_plan_lists_page(ideas_plan: IdeasPlan, page: int) -> None:
    assert ideas_plan.pages == [page]


@then("plan szacuje koszt samych wywołań modelu tekstowego")
def ideas_plan_costs_text_calls(ideas_plan: IdeasPlan) -> None:
    assert ideas_plan.call_kinds == {CALL_LABELS["text"]}
    assert ideas_plan.cost_usd > 0


@then(parsers.parse("opis KDP zaczyna się od tytułu „{title}”"))
def description_starts_with_title(driver: Driver, title: str) -> None:
    description = _book(driver).description
    assert description is not None and description.startswith(f"<b>{title}</b>")


def _copy(driver: Driver) -> BookState:
    state = driver.copy_state()
    assert state is not None, "kopia nie powstała"
    return state


@then("kopia ma te same strony co oryginał")
def copy_has_the_same_pages(driver: Driver) -> None:
    copy = _copy(driver)
    assert copy.status == "completed"
    assert copy.pages == _book(driver).pages
    assert copy.interior_pages == _book(driver).interior_pages


@then(parsers.parse("kopia ma tytuł „{title}” i taki sam początek opisu KDP"))
def copy_has_title(driver: Driver, title: str) -> None:
    copy = _copy(driver)
    assert copy.title == title
    assert copy.description is not None and copy.description.startswith(f"<b>{title}</b>")


@then("kopia ma okładkę z tą samą stroną na przodzie")
def copy_has_the_same_cover(driver: Driver) -> None:
    assert _copy(driver).cover_front is not None
    assert _copy(driver).cover_front == _book(driver).cover_front


@then(parsers.parse("nagłówek A+ kopii to „{headline}”"))
def copy_aplus_headline_is(driver: Driver, headline: str) -> None:
    assert _copy(driver).aplus_headline == headline


@then("kopia kosztowała jedno wywołanie modelu")
def copy_costs_one_call(driver: Driver, before: Before) -> None:
    assert driver.api_calls() == before.api_calls + 1
    assert 0 < _copy(driver).cost_usd < before.book.cost_usd


@then("oryginał jest bez zmian")
def original_unchanged(driver: Driver, before: Before) -> None:
    assert _book(driver) == before.book


@then("kopia nie powstała")
def no_copy(driver: Driver) -> None:
    assert driver.copy_state() is None


@then("poprawka nic nie kosztowała")
def edit_was_free(driver: Driver, before: Before) -> None:
    assert driver.api_calls() == before.api_calls
    assert _book(driver).cost_usd == before.book.cost_usd


@then(parsers.parse("okładka ma na przodzie stronę {page:d}"))
def cover_front_is(driver: Driver, page: int) -> None:
    assert _book(driver).cover_front == f"page_{page:02d}"


@then(parsers.parse("okładka wyróżnia w tytule frazę „{phrase}”"))
def cover_phrase_is(driver: Driver, phrase: str) -> None:
    assert _book(driver).cover_phrase == phrase


@then(parsers.parse("okładka ma miniaturkę z wyników wyszukiwania szerokości {width:d} px"))
def cover_thumb_is(driver: Driver, width: int) -> None:
    assert _book(driver).cover_thumb_px == width


@then(parsers.parse("A+ Content ma układ „{layout}” z modułami: {modules}"))
def aplus_layout_is(driver: Driver, layout: str, modules: str) -> None:
    assert _book(driver).aplus_layout == layout
    assert _book(driver).aplus_modules == tuple(modules.split(", "))


@then(parsers.parse("krok wymagał {count:d} wywołań API"))
def step_calls(driver: Driver, before: Before, count: int) -> None:
    assert driver.api_calls() == before.api_calls + count


@then(parsers.parse("A+ Content ma nagłówek „{headline}”"))
def aplus_headline_is(driver: Driver, headline: str) -> None:
    assert _book(driver).aplus_headline == headline


@then(parsers.parse("książka jest w sprzedaży z ASIN {asin}"))
def book_is_published(driver: Driver, asin: str) -> None:
    assert _book(driver).published_asin == asin


@then("książka ma nowe słowa kluczowe")
def book_has_new_keywords(driver: Driver, before: Before) -> None:
    keywords = _book(driver).keywords
    assert keywords and keywords != before.book.keywords
