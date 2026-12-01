"""Sterownik UI (NFR-14, FR-25): klika w `kdp-studio ui` przez Selenium.

Akcje, których UI jeszcze nie ma (nowa książka, ponowne generowanie), dziedziczy ze sterownika
CLI, tak jak sterownik usług. Stan książki też czyta z plików jak on: to wynik akcji, a nie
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
from selenium.webdriver.remote.webelement import WebElement
from selenium.webdriver.support.ui import WebDriverWait

from kdp_studio.cli import EXIT_CODES, ExitCode
from kdp_studio.ui.book_page import FINALIZE_TAB, PRICE_TAB, TABS_KEY
from kdp_studio.ui.books_page import book_key
from kdp_studio.ui.labels import STEP_DONE, STEP_ERRORS, STEP_PARTIAL
from kdp_studio.ui.price_tab import MARKETS_KEY, market_key
from kdp_studio.ui.step_panel import CLOSE_KEY, FINALIZE_KEY, OUTCOME_KEY, PANEL_KEY
from tests.scenariusze.cli_driver import CliDriver
from tests.scenariusze.driver import Price, Result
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
        close = f"{_css(CLOSE_KEY)} button"  # ten przycisk jest dopiero po końcu kroku
        if self._all(close):  # wynik poprzedniego kroku nie może udawać nowego
            self._click(close)
            self._wait(lambda: not self._all(close) or None, "strona bez starego wyniku")
        self._click(f"{_css(FINALIZE_KEY)} button")
        self._find(close, STEP_TIMEOUT_S)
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
