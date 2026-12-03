"""Sterownik UI (NFR-14, FR-25): klika w `kdp-studio ui` przez Selenium.

Akcje, których UI jeszcze nie ma (nowa książka), dziedziczy ze sterownika CLI, tak jak
sterownik usług. Stan książki też czyta z plików jak on: to wynik akcji, a nie
część strony. Nowa akcja w UI to kolejna metoda nadpisana tutaj.

Elementy strony wskazują klucze widżetów (klasa `st-key-<klucz>`) i role ARIA, nigdy klasy
generowane przez Streamlita ani położenie na stronie.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal

import pytest
from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    NoSuchElementException,
    StaleElementReferenceException,
    TimeoutException,
)
from selenium.webdriver.chrome.webdriver import WebDriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import WebDriverWait

from kdp_studio.cli import EXIT_CODES, ExitCode
from kdp_studio.pipeline.book import find_page
from kdp_studio.pipeline.plan import CALL_LABELS
from kdp_studio.services.common import open_book
from kdp_studio.ui.book_page import FINALIZE_TAB, METADATA_TAB, PAGES_TAB, PRICE_TAB, TABS_KEY
from kdp_studio.ui.books_page import book_key
from kdp_studio.ui.ideas_tab import (
    IDEAS,
    IDEAS_TAB,
    META_KEYS,
    METADATA_EDIT,
    METADATA_SAVE,
    NOT_SAVED,
    REDO_SELECT_KEY,
    SAVED,
)
from kdp_studio.ui.labels import STEP_DONE, STEP_ERRORS, STEP_PARTIAL
from kdp_studio.ui.price_tab import MARKETS_KEY, market_key
from kdp_studio.ui.redo import PAGES
from kdp_studio.ui.step_panel import CLOSE_KEY, FINALIZE_KEY, OUTCOME_KEY, PANEL_KEY
from tests.scenariusze.cli_driver import CliDriver, new_ideas_response
from tests.scenariusze.driver import IdeasPlan, Plan, Price, Result
from tests.scenariusze.fakes import Fakes

PAGE_TIMEOUT_S = 30
STEP_TIMEOUT_S = 120
# Streamlit podmienia elementy przy każdym odświeżeniu strony, więc próbę trzeba powtórzyć.
RETRY = (
    NoSuchElementException,
    StaleElementReferenceException,
    ElementClickInterceptedException,
)
# Słowa na stronie odpowiadają kodom wyjścia z §9.3 (docs/ui.md, UI-3).
CODES = {
    STEP_DONE[1]: ExitCode.OK,
    STEP_PARTIAL[1]: ExitCode.PARTIAL,
    **{label[1]: EXIT_CODES[error] for error, label in STEP_ERRORS.items()},
}
PRICE_TEXT = re.compile(
    r"Koszt druku[^\n]*\s+(?P<cost>[\d.]+) (?P<currency>[A-Z]{3})\s+"
    r"Cena minimalna\s+(?P<minimum>[\d.]+) (?P=currency)"
)


@contextmanager
def chrome() -> Iterator[WebDriver]:
    """Chrome bez okna; pasującego chromedrivera znajduje albo pobiera Selenium Manager."""
    options = webdriver.ChromeOptions()
    options.add_argument("--headless=new")
    options.add_argument("--window-size=1400,1200")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("SE_AVOID_STATS", "true")  # Selenium Manager nie wysyła statystyk
        browser = webdriver.Chrome(options=options)
    try:
        yield browser
    finally:
        browser.quit()


def _css(key: str) -> str:
    return f".st-key-{key}"


def _usd(text: str) -> float:
    """Kwota z `format_usd()`, np. „$0.15 (do $0.45)” → 0.15."""
    match = re.match(r"\$([\d.]+)", text)
    if match is None:
        raise RuntimeError(f"to nie jest kwota: {text}")
    return float(match[1])


class UiDriver(CliDriver):
    def __init__(
        self, capsys: pytest.CaptureFixture[str], fakes: Fakes, browser: WebDriver, url: str
    ) -> None:
        super().__init__(capsys, fakes)
        self._browser = browser
        self._url = url

    def finish_book(self) -> Result:
        self._open_book()
        self._open_tab(FINALIZE_TAB)
        self._find(f"{_css(FINALIZE_KEY)} button")  # panel kroku jest na stronie przed kartami
        self._close_old_result()
        self._click(f"{_css(FINALIZE_KEY)} button")
        return self._outcome()

    def redo_pages(self, pages: list[int]) -> Result:
        """UI-4: zaznaczone strony w galerii, plan z kosztem, potwierdzenie."""
        self._plan_pages(pages)
        self._click(f"{_css(PAGES.key('confirm'))} button")
        return self._outcome()

    def plan_redo_pages(self, pages: list[int]) -> Plan:
        self._plan_pages(pages)
        box = _css(PAGES.key("cost"))
        self._find(f"{box} tbody tr")
        rows = [
            [cell.text for cell in row.find_elements(By.CSS_SELECTOR, "td, th")]
            for row in self._all(f"{box} tbody tr")
        ]
        units = {_usd(row[-1]) for row in rows}
        total = re.search(r"Szacowany koszt\s+\$([\d.]+)", self._text(box))
        if len(units) != 1 or total is None:
            raise RuntimeError(f"plan bez jednej ceny grafiki i sumy:\n{self._text(box)}")
        return Plan(
            pages=[int(row[0].removeprefix("page_")) for row in rows],
            cost_usd=float(total[1]),
            unit_cost_usd=units.pop(),
        )

    def redo_ideas(self, pages: list[int]) -> Result:
        """UI-5: pomysły wybrane na karcie „Pomysły”, plan z kosztem, potwierdzenie."""
        ids = self._idea_ids(pages)
        self._fakes.answer("_LLMMoreIdeas", new_ideas_response(len(ids)))
        self._plan_ideas(ids)
        self._click(f"{_css(IDEAS.key('confirm'))} button")
        return self._outcome()

    def plan_redo_ideas(self, pages: list[int]) -> IdeasPlan:
        self._plan_ideas(self._idea_ids(pages))
        box = _css(IDEAS.key("cost"))
        self._find(f"{box} tbody tr")
        rows = [
            [cell.text for cell in row.find_elements(By.CSS_SELECTOR, "td, th")]
            for row in self._all(f"{box} tbody tr")
        ]
        total = re.search(r"Szacowany koszt\s+\$([\d.]+)", self._text(box))
        if total is None:
            raise RuntimeError(f"plan bez szacowanego kosztu:\n{self._text(box)}")
        labels = [label for label in CALL_LABELS.values() if any(label in r[2] for r in rows)]
        return IdeasPlan(
            pages=self._pages_of([i for row in rows for i in row[0].split(", ")]),
            call_kinds=set(labels),
            cost_usd=float(total[1]),
        )

    def rename_book(self, title: str) -> Result:
        """UI-5: formularz metadanych na karcie „Metadane i opis”."""
        self._open_book()
        self._open_tab(METADATA_TAB)
        self._click(f"{_css(METADATA_EDIT)} summary")
        field = self._find(f"{_css(META_KEYS['title'])} input")
        self._replace_text(field, title)
        self._click(f"{_css(METADATA_SAVE)} button")
        # Kontener wyniku pojawia się przed komunikatem w nim, więc czekamy na sam komunikat.
        box = _css(f"{METADATA_SAVE}_result")

        def outcome() -> str | None:
            text = self._now(box).text
            return text if SAVED in text or NOT_SAVED in text else None

        text = self._wait(outcome, f"wynik zapisu w {box}")
        code = ExitCode.VALIDATION_ERROR if NOT_SAVED in text else ExitCode.OK
        return Result(code, text)

    def _plan_ideas(self, ids: list[str]) -> None:
        self._open_book()
        self._open_tab(IDEAS_TAB)
        self._close_old_result()
        select = _css(REDO_SELECT_KEY)
        for idea_id in ids:
            self._choose(select, f"{idea_id} ·")
        self._click(f"{_css(IDEAS.key('plan'))} button")
        self._find(f"{_css(IDEAS.key('confirm'))} button")

    def _choose(self, select: str, prefix: str) -> None:
        """Pozycja listy wielokrotnego wyboru, której tekst zaczyna się od `prefix`."""
        self._click(f"{select} [role=combobox]")
        self._click("[role=option]", lambda option: option.text.startswith(prefix))
        self._wait(lambda: prefix in self._now(select).text or None, f"wybrane: {prefix}")

    def _replace_text(self, field: WebElement, text: str) -> None:
        """Nowa treść pola tekstowego; Ctrl+A działa różnie na systemach, Backspace wszędzie."""
        self._browser.execute_script("arguments[0].scrollIntoView({block: 'center'})", field)
        field.click()
        field.send_keys(Keys.END, Keys.BACKSPACE * len(field.get_attribute("value") or ""))
        field.send_keys(text)
        self._wait(lambda: field.get_attribute("value") == text or None, f"pole z „{text}”")

    def _plan_pages(self, pages: list[int]) -> None:
        manifest = open_book(self._book_dir()).manifest
        names = []
        for number in pages:
            page = find_page(manifest, str(number))
            if page is None:
                raise RuntimeError(f"książka nie ma strony {number}")
            names.append(page.name)
        self._open_book()
        self._open_tab(PAGES_TAB)
        self._close_old_result()
        for name in names:
            self._check(_css(PAGES.item(name)))
        self._click(f"{_css(PAGES.key('plan'))} button")
        self._find(f"{_css(PAGES.key('confirm'))} button")

    def _check(self, box: str) -> None:
        """Zaznacza pole wyboru i czeka, aż strona to pokaże."""
        self._click(f"{box} label")
        self._wait(lambda: self._now(f"{box} input").is_selected() or None, box)

    def _close_old_result(self) -> None:
        """Wynik poprzedniego kroku nie może udawać nowego."""
        close = f"{_css(CLOSE_KEY)} button"  # ten przycisk jest dopiero po końcu kroku
        if self._all(close):
            self._click(close)
            self._wait(lambda: not self._all(close) or None, "strona bez starego wyniku")

    def _outcome(self) -> Result:
        """Wynik kroku z panelu, po jego końcu."""
        self._find(f"{_css(CLOSE_KEY)} button", STEP_TIMEOUT_S)
        outcome = self._text(_css(OUTCOME_KEY))
        output = self._text(_css(PANEL_KEY))
        codes = [code for words, code in CODES.items() if words in outcome]
        if len(codes) != 1:
            raise RuntimeError(f"krok nie ma wyniku usługi:\n{output}")
        return Result(codes[0], output)

    def book_price(self, market: str) -> Price:
        self._open_book()
        self._open_tab(PRICE_TAB)
        self._click(f"{_css(MARKETS_KEY)} [role=combobox]")
        self._click("[role=option]", lambda option: option.text.startswith(f"{market} ("))

        def read() -> re.Match[str] | None:
            if f"{market} (" not in self._now(_css(MARKETS_KEY)).text:
                return None  # strona nie ma jeszcze wybranego rynku
            return PRICE_TEXT.search(self._now(_css(market_key(market))).text)

        match = self._wait(read, f"ceny na rynku {market}")
        return Price(Decimal(match["cost"]), Decimal(match["minimum"]), match["currency"])

    def _open_book(self) -> None:
        """Od listy książek, jak użytkownik po otwarciu UI. Każda akcja to nowa sesja."""
        self._browser.get(self._url)
        self._click(f"{_css(book_key(self._book_dir().name))} a")

    def _open_tab(self, name: str) -> None:
        self._click(f"{_css(TABS_KEY)} [role=tab]", lambda tab: tab.text == name)

    # --- Czekanie na stan strony, bez stałych pauz ---------------------------------------------

    def _now(self, css: str) -> WebElement:
        return self._browser.find_element(By.CSS_SELECTOR, css)

    def _all(self, css: str) -> list[WebElement]:
        return self._browser.find_elements(By.CSS_SELECTOR, css)

    def _find(self, css: str, timeout_s: float = PAGE_TIMEOUT_S) -> WebElement:
        return self._wait(lambda: self._now(css), css, timeout_s)

    def _text(self, css: str) -> str:
        return self._wait(lambda: self._now(css).text, css)

    def _click(self, css: str, matches: Callable[[WebElement], bool] = lambda _: True) -> None:
        """Klika pierwszy pasujący element, gdy jest widoczny i aktywny."""

        def click() -> bool:
            for element in self._all(css):
                if element.is_displayed() and element.is_enabled() and matches(element):
                    # Na środek ekranu: przy krawędzi klik trafiłby w przyklejony nagłówek.
                    self._browser.execute_script(
                        "arguments[0].scrollIntoView({block: 'center'})", element
                    )
                    element.click()
                    return True
            return False

        self._wait(click, css)

    def _wait[T](
        self, ready: Callable[[], T | None], what: str, timeout_s: float = PAGE_TIMEOUT_S
    ) -> T:
        wait = WebDriverWait(self._browser, timeout_s, poll_frequency=0.1, ignored_exceptions=RETRY)
        try:
            result = wait.until(lambda _: ready())
        except TimeoutException as e:
            # Strona, która nie działa, to nie niespełniony krok scenariusza (`@planowane`).
            raise RuntimeError(f"na stronie nie ma: {what}") from e
        assert result is not None
        return result
