"""Sterownik UI (NFR-14, FR-25): klika w `kdp-studio ui` przez Selenium.

Akcje, których UI jeszcze nie ma (tryb ścisły), dziedziczy ze sterownika CLI, tak jak
sterownik usług. Stan książki też czyta z plików jak on: to wynik akcji, a nie część strony.
Nowa akcja w UI to kolejna metoda nadpisana tutaj.

Elementy strony wskazują klucze widżetów (klasa `st-key-<klucz>`) i role ARIA, nigdy klasy
generowane przez Streamlita ani położenie na stronie.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest
import yaml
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
from kdp_studio.ui import add_pages, market_copy, published
from kdp_studio.ui.aplus_tab import APLUS, LAYOUT_KEY, LAYOUTS, TEXTS_EDIT, TEXTS_SAVE, text_key
from kdp_studio.ui.book_limit import LIMIT_KEY
from kdp_studio.ui.book_page import (
    APLUS_TAB,
    COVER_TAB,
    FINALIZE_TAB,
    METADATA_TAB,
    PAGES_TAB,
    PRICE_TAB,
    TABS_KEY,
)
from kdp_studio.ui.books_page import NEW_BOOK_KEY, book_key
from kdp_studio.ui.cover_tab import COVER as COVER_BOX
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
from kdp_studio.ui.new_book_page import CHECK_KEY, CONFIRM_KEY, FIELDS, FORM_KEY
from kdp_studio.ui.price_tab import MARKETS_KEY, market_key
from kdp_studio.ui.published import force_key
from kdp_studio.ui.redo import PAGES
from kdp_studio.ui.step_panel import CLOSE_KEY, FINALIZE_KEY, OUTCOME_KEY, PANEL_KEY, STOP_KEY
from kdp_studio.ui.story_form import ADD_KEY, SCENES_ON, SCENES_UPLOAD, SECTION_KEY, row_key
from kdp_studio.ui.wizard import COVER, DONE_KEY, FRONT, IMAGES
from kdp_studio.ui.wizard import FINALIZE_KEY as WIZARD_FINALIZE_KEY
from tests.conftest import user_scenes_answer
from tests.scenariusze.cli_driver import (
    MORE_IDEAS,
    CliDriver,
    ideas_with_name,
    new_ideas_response,
)
from tests.scenariusze.driver import IdeasPlan, Plan, Price, Result
from tests.scenariusze.fakes import Fakes

PAGE_TIMEOUT_S = 30
STEP_TIMEOUT_S = 120
LIST_OPEN_S = 2  # tyle czeka na pozycje listy, zanim kliknie ją ponownie
NUMBER_TIMEOUT_S = 5.0  # jedna próba wpisania liczby (_number), potem następna
STABLE_S = 0.5  # tyle po Enterze pole ma pokazywać wartość przy bezczynnej stronie
PLAN_TRIES = 3  # kliknięcia „Pokaż plan i koszt”, gdy przycisk potwierdzenia się nie pojawia
IDLE = {"initial", "notRunning"}  # data-test-script-state bez trwającego przebiegu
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


def _same_number(shown: str, value: str) -> bool:
    """Wartość pola liczby po zatwierdzeniu (Streamlit formatuje ją po swojemu, np. 2.50)."""
    try:
        return float(shown) == float(value)
    except ValueError:
        return shown == value


class UiDriver(CliDriver):
    def __init__(
        self, capsys: pytest.CaptureFixture[str], fakes: Fakes, browser: WebDriver, url: str
    ) -> None:
        super().__init__(capsys, fakes)
        self._browser = browser
        self._url = url

    def new_book(
        self, theme: str, pages: int, *, max_cost: str | None = None, strict: bool = False
    ) -> Result:
        """UI-6: formularz, plan i pomysły, potem kreator krok po kroku do gotowej książki."""
        if strict:  # formularz nie ma trybu ścisłego
            return super().new_book(theme, pages, max_cost=max_cost, strict=strict)
        self._new_book_form(theme)
        self._number(FIELDS["pages"], str(pages))
        if max_cost is not None:
            self._number(FIELDS["max_cost"], max_cost)
        return self._create_book()

    def new_book_from_scenes(self, theme: str, scenes: list[str]) -> Result:
        """UI-10: przełącznik „Mam własne sceny” i plik scen; tabelę (siatka na `canvas`)
        sprawdzają testy AppTest."""
        path = Path("sceny.yaml").resolve()
        data = [{"title": f"Scena {i}", "scene": scene} for i, scene in enumerate(scenes, 1)]
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        numbered = [{"number": i, "scene": s, "elements": []} for i, s in enumerate(scenes, 1)]
        self._fakes.answer("_LLMUserScenes", user_scenes_answer(numbered))
        self._new_book_form(theme)
        self._toggle(_css(SCENES_ON), on=True)
        self._find(f"{_css(SCENES_UPLOAD)} input[type=file]").send_keys(str(path))
        self._wait(lambda: "Wczytano sceny" in self._text(_css(FORM_KEY)) or None, "sceny z pliku")
        return self._create_book()

    def new_book_with_character(self, theme: str, pages: int, name: str, look: str) -> Result:
        """UI-10: sekcja „Bohaterowie”, wygląd i imię wpisane w pola."""
        self._fakes.answer("_LLMIdeas", ideas_with_name(name))
        self._new_book_form(theme)
        self._number(FIELDS["pages"], str(pages))
        section = _css(SECTION_KEY)
        if self._find(f"{section} details").get_attribute("open") is None:
            self._click(f"{section} summary")
        self._click(f"{_css(ADD_KEY)} button")
        self._replace_text(self._find(f"{_css(row_key(1, 'look'))} textarea"), look)
        self._replace_text(self._find(f"{_css(row_key(1, 'name'))} input"), name)
        self._find(f"{_css(row_key(1, 'name'))} input").send_keys(Keys.ENTER)
        return self._create_book()

    def _new_book_form(self, theme: str) -> None:
        """Formularz nowej książki z tematem i profilami jak w sterowniku CLI."""
        self._browser.get(self._url)
        self._click(f"{_css(NEW_BOOK_KEY)} a")
        self._replace_text(self._find(f"{_css(FIELDS['theme'])} input"), theme)
        self._profile("age", "przedszkole")
        self._profile("style", "kawaii")

    def _create_book(self) -> Result:
        """Plan, potwierdzenie i kreator krok po kroku do gotowej książki."""
        self._show_plan(CHECK_KEY, CONFIRM_KEY)
        self._confirm(CONFIRM_KEY)
        outputs = []
        while True:
            result = self._outcome()
            outputs.append(result.output)
            if result.code != ExitCode.OK:
                return Result(result.code, "\n".join(outputs))
            self._click(f"{_css(CLOSE_KEY)} button")  # „Dalej”
            if not self._next_step():
                return Result(ExitCode.OK, "\n".join(outputs))

    def _next_step(self) -> bool:
        """Uruchamia krok, który kreator pokazuje jako następny; False: książka gotowa."""
        plans = {_css(kind.key("plan")): kind for kind in (IMAGES, FRONT, COVER)}
        finalize = f"{_css(WIZARD_FINALIZE_KEY)} button"

        def shown() -> str | None:
            for css in [*(f"{c} button" for c in plans), finalize, _css(DONE_KEY)]:
                if self._all(css):
                    return css
            return None

        css = self._wait(shown, "następny krok kreatora")
        if css == _css(DONE_KEY):
            return False
        if css == finalize:
            self._click(css)
        else:
            kind = plans[css.removesuffix(" button")]
            self._show_plan(kind.key("plan"), kind.key("confirm"))
            self._confirm(kind.key("confirm"))
        return True

    def _profile(self, name: str, key: str) -> None:
        """Profil z listy; pozycja ma postać „Nazwa · klucz”."""
        box = _css(FIELDS[name])
        self._pick(f"{box} [role=combobox]", lambda option: option.text.endswith(f"· {key}"))
        # Wybrana pozycja to wartość pola wyszukiwania, a nie tekst elementu.
        chosen = f"{box} input"
        self._wait(
            lambda: (self._now(chosen).get_attribute("value") or "").endswith(f"· {key}") or None,
            f"{name}: {key}",
        )

    def _number(self, key: str, value: str) -> None:
        """Pole liczby: nowa wartość zatwierdzona Enterem, potem sprawdzona po przebiegu skryptu.

        Pisanie w trakcie przebiegu bywa przerwane: Streamlit rysuje pole od nowa ze starą
        wartością, a dopisana cyfra daje np. „18”, które pole przycina do maksimum (CI #165:
        8 nowych stron zamiast tego 14). Dlatego najpierw bezczynność, a po Enterze kontrola
        wartości w świeżo narysowanym polu i najwyżej dwie kolejne próby."""
        css = f"{_css(key)} input"
        for _ in range(3):
            self._wait(lambda: self._idle() or None, "strona bez trwającego przebiegu")
            field = self._find(css)
            self._replace_text(field, value)
            field.send_keys(Keys.ENTER)

            try:
                self._wait(
                    partial(self._committed, css, value, []),
                    f"pole {key} z „{value}”",
                    NUMBER_TIMEOUT_S,
                )
                return
            except RuntimeError:
                continue  # inna wartość po przebiegu: wpisz jeszcze raz
        raise RuntimeError(f"pole {key} nie przyjęło wartości {value}")

    def finish_book(self) -> Result:
        self._open_book()
        self._open_tab(FINALIZE_TAB)
        self._find(f"{_css(FINALIZE_KEY)} button")  # panel kroku jest na stronie przed kartami
        self._close_old_result()
        self._click(f"{_css(FINALIZE_KEY)} button")
        return self._outcome()

    def make_cover(self, front_page: int, *, force: bool = False) -> Result:
        """UI-7: karta „Okładka”: bez koloru i bez wyboru stron modelem, strona na przodzie,
        plan bez kosztu i potwierdzenie. Opublikowana książka (UI-8): bez pola „Zmieniam mimo
        publikacji” przycisk planu jest nieaktywny, co UI mówi zamiast błędu danych."""
        manifest = open_book(self._book_dir()).manifest
        page = find_page(manifest, str(front_page))
        if page is None:
            raise RuntimeError(f"książka nie ma strony {front_page}")
        self._open_book()
        self._open_tab(COVER_TAB)
        self._close_old_result()
        self._toggle(_css(COVER_BOX.key("color")), on=False)
        self._toggle(_css(COVER_BOX.key("select")), on=False)
        self._select(_css(COVER_BOX.key("page")), page.name)
        if manifest.published is not None:
            if not force:
                plan = self._find(f"{_css(COVER_BOX.key('plan'))} button")
                if plan.is_enabled():
                    raise RuntimeError("plan okładki opublikowanej książki bez potwierdzenia")
                return Result(ExitCode.VALIDATION_ERROR, self._text(_css(COVER_BOX.prefix)))
            self._check(_css(force_key(COVER_BOX.prefix)))
        self._show_plan(COVER_BOX.key("plan"), COVER_BOX.key("confirm"))
        self._confirm(COVER_BOX.key("confirm"))
        return self._outcome()

    def mark_published(self, asin: str) -> Result:
        """UI-8: przycisk „Opublikowano” w nagłówku książki, ASIN w formularzu i „Zapisz”."""
        self._open_book()
        self._click(f"{_css(published.OPEN)} button")
        field = self._find(f"{_css(published.ASIN)} input")
        self._replace_text(field, asin)
        self._click(f"{_css(published.SAVE)} button")

        def outcome() -> Result | None:
            if self._all(_css(published.RESULT)):
                return Result(ExitCode.OK, self._now(_css(published.RESULT)).text)
            errors = self._all("[role=dialog] [data-testid=stAlertContentError]")
            if errors:
                return Result(ExitCode.VALIDATION_ERROR, "\n".join(e.text for e in errors))
            return None

        return self._wait(outcome, "wynik zapisu publikacji")

    def market_copy(self, market: str) -> Result:
        """FR-29: „Kopia na inny rynek” w nagłówku książki, rynek, plan i potwierdzenie. Rynku
        o tym samym języku nie ma na liście, co UI mówi zamiast błędu danych."""
        self._open_book()
        self._find(f"{_css(TABS_KEY)} [role=tab]")  # panel starego kroku jest przed kartami
        self._close_old_result()
        self._click(f"{_css(market_copy.OPEN_KEY)} button")
        box = _css(market_copy.MARKET_KEY)
        prefix = f"{market} ("
        options = self._options(f"{box} [role=combobox]")
        if not any(text.startswith(prefix) for text in options):
            return Result(ExitCode.VALIDATION_ERROR, "\n".join(options))
        self._pick(f"{box} [role=combobox]", lambda option: option.text.startswith(prefix))
        self._wait(
            lambda: (
                (self._now(f"{box} input").get_attribute("value") or "").startswith(prefix) or None
            ),
            f"rynek {market}",
        )
        kind = market_copy.COPY
        self._show_plan(kind.key("plan"), kind.key("confirm"))
        self._confirm(kind.key("confirm"))
        return self._outcome()

    def make_aplus(self, layout: str | None = None) -> Result:
        """UI-7: karta „A+ Content”: układ, plan z kosztem i potwierdzenie."""
        self._answer_aplus()
        self._open_book()
        self._open_tab(APLUS_TAB)
        self._close_old_result()
        if layout is not None:
            name = next(text for key, text in LAYOUTS.items() if key == layout)
            self._click(f"{_css(LAYOUT_KEY)} button", lambda option: option.text.strip() == name)
        self._toggle(_css(APLUS.key("qa")), on=False)
        self._show_plan(APLUS.key("plan"), APLUS.key("confirm"))
        self._confirm(APLUS.key("confirm"))
        return self._outcome()

    def edit_aplus_headline(self, headline: str) -> Result:
        """UI-7: formularz tekstów A+ na karcie „A+ Content”."""
        self._open_book()
        self._open_tab(APLUS_TAB)
        self._click(f"{_css(TEXTS_EDIT)} summary")
        field = self._find(f"{_css(text_key('header_fan.headline'))} input")
        self._replace_text(field, headline)
        self._click(f"{_css(TEXTS_SAVE)} button")
        return self._saved(_css(f"{TEXTS_SAVE}_result"))

    def _toggle(self, box: str, *, on: bool) -> None:
        """Przełącznik w żądanym położeniu; czeka, aż strona to pokaże."""
        if self._find(f"{box} input").is_selected() != on:
            self._click(f"{box} label")
        self._wait(lambda: self._now(f"{box} input").is_selected() == on or None, box)

    def _select(self, box: str, text: str) -> None:
        """Pozycja listy wyboru o tekście `text`; wybrana to wartość pola wyszukiwania."""
        self._pick(f"{box} [role=combobox]", lambda option: option.text == text)
        self._wait(
            lambda: (self._now(f"{box} input").get_attribute("value") or "") == text or None,
            f"{box}: {text}",
        )

    def add_pages(self, count: int) -> Result:
        """UI-11: ramka „Dodaj strony” nad galerią, liczba stron, plan i potwierdzenie. Ramki
        nie ma dla opublikowanej książki, a pole nie przyjmie więcej stron, niż pozwala
        FR-32: UI mówi to zamiast błędu danych."""
        self._fakes.answer("_LLMMoreIdeas", MORE_IDEAS)
        self._open_book()
        self._open_tab(PAGES_TAB)
        self._close_old_result()
        self._find(_css(PAGES.item("page_01")))  # galeria już jest na stronie
        frame = _css(add_pages.FRAME_KEY)
        if not self._all(frame):
            return Result(ExitCode.VALIDATION_ERROR, "na stronie nie ma ramki „Dodaj strony”")
        if self._find(f"{frame} details").get_attribute("open") is None:
            self._click(f"{frame} summary")
        top = self._find(f"{_css(add_pages.COUNT_KEY)} input").get_attribute("max")
        if top is None:
            raise RuntimeError("pole liczby nowych stron bez górnej granicy")
        if count > int(top):
            return Result(
                ExitCode.VALIDATION_ERROR,
                f"pole przyjmuje najwyżej {top} stron\n{self._text(frame)}",
            )
        self._number(add_pages.COUNT_KEY, str(count))
        kind = add_pages.ADD_PAGES
        self._show_plan(kind.key("plan"), kind.key("confirm"))
        self._confirm(kind.key("confirm"))
        return self._outcome()

    def _committed(self, css: str, value: str, since: list[float]) -> bool | None:
        """Pole pokazuje `value` przy bezczynnej stronie od co najmniej STABLE_S. Bezczynność
        tuż po Enterze bywa sprzed przebiegu, który Enter dopiero uruchomi."""
        shown = self._now(css).get_attribute("value") or ""
        if not (self._idle() and _same_number(shown, value)):
            since.clear()
            return None
        since[:1] = since[:1] or [time.monotonic()]
        return (time.monotonic() - since[0] >= STABLE_S) or None

    def _show_plan(self, plan: str, confirm: str) -> None:
        """„Pokaż plan i koszt”, aż pojawi się „Potwierdź”: klik w przebiegu, który Streamlit
        przerwał, bywa zgubiony mimo kontroli bezczynności (CI #165)."""
        for _ in range(PLAN_TRIES):
            self._click(f"{_css(plan)} button")
            try:
                self._find(f"{_css(confirm)} button", NUMBER_TIMEOUT_S)
                return
            except RuntimeError:
                continue
        raise RuntimeError(f"po {PLAN_TRIES} kliknięciach {plan} nie ma {confirm}")

    def _confirm(self, confirm: str) -> None:
        """„Potwierdź”, aż krok ruszy (panel z „Stop” albo z wynikiem). Klik w przebiegu, który
        Streamlit przerwał, bywa zgubiony mimo kontroli bezczynności, tak jak przy planie: wtedy
        nic nie rusza, a `_outcome()` czekałby na wynik do końca STEP_TIMEOUT_S (CI #168)."""
        button = f"{_css(confirm)} button"
        started = f"{_css(STOP_KEY)} button, {_css(CLOSE_KEY)} button"
        for _ in range(PLAN_TRIES):
            self._click(button)
            try:
                self._wait(
                    lambda: self._all(started) or None, f"krok po {confirm}", NUMBER_TIMEOUT_S
                )
                return
            except RuntimeError:
                if not self._all(button):
                    return  # przycisku już nie ma, więc krok ruszył; wynik sprawdzi _outcome()
        raise RuntimeError(f"po {PLAN_TRIES} kliknięciach {confirm} krok nie ruszył")

    def continue_book(self) -> Result:
        """UI-6: kreator od bieżącego kroku (po nowych stronach: grafiki) do gotowej książki."""
        self._open_book()
        self._find(f"{_css(TABS_KEY)} [role=tab]")  # panel starego kroku jest przed kartami
        self._close_old_result()
        outputs = []
        while self._next_step():
            result = self._outcome()
            outputs.append(result.output)
            if result.code != ExitCode.OK:
                return Result(result.code, "\n".join(outputs))
            self._click(f"{_css(CLOSE_KEY)} button")  # „Dalej”
        return Result(ExitCode.OK, "\n".join(outputs))

    def redo_pages(self, pages: list[int]) -> Result:
        """UI-4: zaznaczone strony w galerii, plan z kosztem, potwierdzenie."""
        self._plan_pages(pages)
        self._confirm(PAGES.key("confirm"))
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
        limit = re.search(r"Limit książki\s+\$([\d.]+)", self._text(box))
        if len(units) != 1 or total is None or limit is None:
            raise RuntimeError(f"plan bez jednej ceny grafiki, sumy i limitu:\n{self._text(box)}")
        return Plan(
            pages=[int(row[0].removeprefix("page_")) for row in rows],
            cost_usd=float(total[1]),
            unit_cost_usd=units.pop(),
            limit_usd=float(limit[1]),
        )

    def change_limit(self, limit: str) -> Result:
        """Pole „Limit kosztu” w nagłówku strony książki (#128)."""
        self._open_book()
        self._click(f"{_css(LIMIT_KEY)} button")
        self._number(f"{LIMIT_KEY}_value", limit)
        self._click(f"{_css(LIMIT_KEY + '_save')} button")
        box = _css(f"{LIMIT_KEY}_result")

        def outcome() -> str | None:
            return self._now(box).text or None

        text = self._wait(outcome, "wynik zapisu limitu")
        code = ExitCode.VALIDATION_ERROR if "Nie zapisano" in text else ExitCode.OK
        return Result(code, text)

    def redo_ideas(self, pages: list[int]) -> Result:
        """UI-5: pomysły wybrane na karcie „Pomysły”, plan z kosztem, potwierdzenie."""
        ids = self._idea_ids(pages)
        self._fakes.answer("_LLMMoreIdeas", new_ideas_response(len(ids)))
        self._plan_ideas(ids)
        self._confirm(IDEAS.key("confirm"))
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
        return self._saved(_css(f"{METADATA_SAVE}_result"))

    def _saved(self, box: str) -> Result:
        """Wynik zapisu pliku w procesie strony (UI-5, UI-7)."""

        # Kontener wyniku pojawia się przed komunikatem w nim, więc czekamy na sam komunikat.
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
        self._pick(f"{select} [role=combobox]", lambda option: option.text.startswith(prefix))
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
        self._pick(
            f"{_css(MARKETS_KEY)} [role=combobox]",
            lambda option: option.text.startswith(f"{market} ("),
        )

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

    def _idle(self) -> bool:
        """Skrypt strony nie działa (stan z atrybutu, który Streamlit wystawia dla testów)."""
        app = self._all("[data-testid=stApp]")
        return bool(app) and app[0].get_attribute("data-test-script-state") in IDLE

    def _find(self, css: str, timeout_s: float = PAGE_TIMEOUT_S) -> WebElement:
        return self._wait(lambda: self._now(css), css, timeout_s)

    def _text(self, css: str) -> str:
        return self._wait(lambda: self._now(css).text, css)

    def _click(self, css: str, matches: Callable[[WebElement], bool] = lambda _: True) -> None:
        """Klika pierwszy pasujący element, gdy jest widoczny i aktywny."""

        def click() -> bool:
            # Klik w trakcie rysowania strony bywa zgubiony: Streamlit przerywa skrypt, a
            # przycisk narysowany w przerwanym przebiegu nie wywołuje swojej funkcji.
            if not self._idle():
                return False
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

    def _list_opener(self, combobox: str) -> Callable[[], list[WebElement]]:
        """Pozycje otwartej listy wyboru; zamkniętą otwiera. Odświeżenie strony po poprzedniej
        zmianie potrafi zamknąć listę zaraz po kliknięciu, więc próba się powtarza."""
        clicked: float | None = None

        def options() -> list[WebElement]:
            nonlocal clicked
            found = self._all("[role=option]")
            now = time.monotonic()
            waiting = clicked is not None and now - clicked < LIST_OPEN_S
            if not found and not waiting and self._idle():
                field = self._now(combobox)
                self._browser.execute_script(
                    "arguments[0].scrollIntoView({block: 'center'})", field
                )
                field.click()
                clicked = now
            return found

        return options

    def _options(self, combobox: str) -> list[str]:
        """Teksty pozycji listy wyboru; lista zostaje otwarta."""
        options = self._list_opener(combobox)
        return self._wait(lambda: [o.text for o in options()] or None, f"lista {combobox}")

    def _pick(self, combobox: str, matches: Callable[[WebElement], bool]) -> None:
        """Klika pierwszą pasującą pozycję listy wyboru."""
        options = self._list_opener(combobox)

        def pick() -> bool:
            for option in options():
                if option.is_displayed() and matches(option):
                    option.click()
                    return True
            return False

        self._wait(lambda: pick() or None, f"pozycja listy {combobox}")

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
