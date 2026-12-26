"""FR-25, UI-7: okładka, strony wstępne i A+ z opcjami w `AppTest`.

Plan i koszt liczy usługa w procesie strony, bez wywołań API; krok startuje dopiero po
potwierdzeniu, a okładka bez koloru i strony wstępne bez nowych grafik także bez kosztu.
Proces kroku jest tu fałszywy (`records`): zapisuje żądanie, które dostał. Teksty A+ zapisuje
usługa w procesie strony. Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline import cmyk
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.providers.fake import FakeTextProvider
from kdp_studio.services import cover as cover_service
from tests.conftest import banner_texts_response
from tests.fake_step import records, until
from tests.test_aplus import GOOD
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import (
    aplus_tab,
    book_page,
    cover_tab,
    front_tab,
    redo,
    step_panel,
    wizard,
)
from kdp_studio.ui.aplus_view import editor_page
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

PAGES = 12  # z 2 stronami wstępnymi 26 stron, więc powstaje interior.pdf
NAME = BOOK_DIR.name
TEXTS = BOOK_DIR / "aplus" / "texts.yaml"
Open = Callable[[str], AppTest]
Job = Callable[..., Path]


@pytest.fixture(autouse=True)
def naive_cmyk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Okładka bez profilu ICC: testowe ustawienia go nie mają (plan w UI i CLI)."""
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    monkeypatch.setattr(cmyk, "converter_from", lambda settings: NaiveConverter())
    monkeypatch.setattr(
        cover_tab,
        "cover_plan",
        lambda config, request, progress: cover_service.cover_plan(
            config, request, progress, lambda settings: NaiveConverter()
        ),
    )


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


@pytest.fixture
def aplus_book(book: Path, fake_text_provider: FakeTextProvider) -> Path:  # noqa: F811
    fake_text_provider.routes["_AplusTexts"] = GOOD
    assert main(["cover", str(BOOK_DIR), "--no-color", "--no-select-pages"]) == ExitCode.OK
    assert main(["aplus", str(BOOK_DIR)]) == ExitCode.OK
    return book


@pytest.fixture
def open_tab(monkeypatch: pytest.MonkeyPatch) -> Open:
    def show(tab: str) -> AppTest:
        app = go_to(start_ui(monkeypatch), BOOK_URL)
        app.query_params["book"] = NAME
        app.session_state[book_page.TABS_KEY] = tab
        app.run()
        assert not app.exception
        return app

    return show


@pytest.fixture
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Job]:
    """`job(result)`: fałszywy proces kroku; zwraca plik z żądaniem, które dostał."""
    runners: list[StepRunner] = []

    def install(result: dict[str, Any] | None = None) -> Path:
        path = tmp_path / f"job_{len(runners)}.json"
        events = [{"event": "result", "data": result}] if result else []
        runner = StepRunner(records(path, *events))
        runners.append(runner)
        for module in (step_panel, book_page, redo, wizard, front_tab):
            monkeypatch.setattr(module, "step_runner", lambda: runner)
        return path

    yield install
    for runner in runners:
        for run in list(runner._runs.values()):
            run.wait(30)


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


def _sent(job: Path) -> dict[str, Any]:
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    data = json.loads(job.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _edit_manifest(change: Callable[[dict[str, Any]], None]) -> None:
    path = BOOK_DIR / "manifest.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(json.dumps(data), encoding="utf-8")


def _files(book: Path) -> dict[str, bytes]:
    return {str(p.relative_to(book)): p.read_bytes() for p in book.rglob("*") if p.is_file()}


# --- Okładka ---------------------------------------------------------------------------------


def test_cover_options_start_from_settings(book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.COVER_TAB)
    kind = cover_tab.COVER
    assert app.toggle(key=kind.key("color")).value is True
    assert app.toggle(key=kind.key("select")).value is True
    assert app.toggle(key=kind.key("spine_band")).value is False
    assert app.segmented_control(key=kind.key("title_color")).value == "palette"
    assert app.selectbox(key=kind.key("page")).value == cover_tab.AUTO
    assert app.multiselect(key=kind.key("thumbs")).value == []
    assert set(app.multiselect(key=kind.key("thumbs")).options) == {
        f"page_{n:02d}" for n in range(1, PAGES + 1)
    }
    assert "kdp-studio cover" in texts(app)  # okładki jeszcze nie ma


def test_cover_without_color_runs_without_cost(book: Path, open_tab: Open, job: Job) -> None:
    sent = job()
    before = _files(book)
    kind = cover_tab.COVER
    app = open_tab(book_page.COVER_TAB)
    app.toggle(key=kind.key("color")).set_value(False)
    app.toggle(key=kind.key("select")).set_value(False)
    app.toggle(key=kind.key("back_text")).set_value(True)
    app.selectbox(key=kind.key("page")).set_value("page_03")
    app.multiselect(key=kind.key("thumbs")).set_value(["page_01", "page_05", "page_07"])
    app.segmented_control(key=kind.key("title_color")).set_value("config")
    app = _click(app.run(), kind.key("plan"))
    text = texts(app)
    assert cover_tab.FREE in text
    assert "przód page_03, miniatury page_01, page_05, page_07" in text
    confirm = app.button(key=kind.key("confirm"))
    assert "bez kosztu" in str(confirm.label) and not confirm.disabled
    assert _files(book) == before  # plan niczego nie zapisuje

    _click(app, kind.key("confirm"))
    request = _sent(sent)
    assert request["step"] == "cover"
    cover = request["request"]["values"]["cover"]
    assert cover["color"] is False and cover["select_pages"] is False
    assert cover["back_text"] is True and cover["spine_band"] is False
    assert cover["page"] == "page_03"
    assert cover["thumbnails"] == ["page_01", "page_05", "page_07"]
    assert cover["template"] is None
    assert cover["title_color"] == "config"


def test_cover_age_badge_options_go_into_the_request(book: Path, open_tab: Open, job: Job) -> None:
    """FR-31: tryb podtytułu, napis i kształt plakietki; „Nowe grafiki” dopiero przy okładce."""
    sent = job()
    kind = cover_tab.COVER
    app = open_tab(book_page.COVER_TAB)
    assert app.segmented_control(key=kind.key("subtitle_mode")).value == "auto"
    assert app.segmented_control(key=kind.key("badge_label")).value == "ages"
    assert app.selectbox(key=kind.key("badge_shape")).value == "auto"
    assert kind.key("new_images") not in _keys(app)  # okładki jeszcze nie ma
    app.segmented_control(key=kind.key("subtitle_mode")).set_value("text")
    app = app.run()
    assert app.selectbox(key=kind.key("badge_shape")).disabled  # bez plakietki
    app.segmented_control(key=kind.key("subtitle_mode")).set_value("none")
    app = app.run()
    assert app.selectbox(key=kind.key("badge_shape")).disabled  # sam tytuł (FR-31)
    app.toggle(key=kind.key("color")).set_value(False)
    app.toggle(key=kind.key("select")).set_value(False)
    app.segmented_control(key=kind.key("subtitle_mode")).set_value("badge_small_subtitle")
    app = app.run()
    app.segmented_control(key=kind.key("badge_label")).set_value("kids")
    app.selectbox(key=kind.key("badge_shape")).set_value("heart")
    app = _click(app.run(), kind.key("plan"))
    _click(app, kind.key("confirm"))
    cover = _sent(sent)["request"]["values"]["cover"]
    assert cover["subtitle_mode"] == "badge_small_subtitle"
    assert (cover["badge_label"], cover["badge_shape"]) == ("kids", "heart")
    assert cover["new_images"] is None


def test_cover_colors_go_into_the_request(book: Path, open_tab: Open, job: Job) -> None:
    """UI-7c: wybrane kolory i otoczka idą do żądania; bez wyboru zostają ustawienia."""
    app = open_tab(book_page.COVER_TAB)
    kind = cover_tab.COVER
    assert app.segmented_control(key=kind.key("title_color")).value == "palette"
    assert app.segmented_control(key=kind.key("badge_fill")).value == "auto"
    assert app.segmented_control(key=kind.key("badge_text")).value == "config"
    assert app.toggle(key=kind.key("title_halo")).value is False
    app.toggle(key=kind.key("color")).set_value(False)
    app.segmented_control(key=kind.key("title_color")).set_value("pick")
    app.segmented_control(key=kind.key("badge_fill")).set_value("pick")
    app.toggle(key=kind.key("title_halo")).set_value(True)
    app.run()
    app.color_picker(key=kind.key("title_color_pick")).set_value("#fd5ea5")
    app.run()
    # Próbka białego wpisuje kolor do pola; biały napis na niej ma za mały kontrast.
    _click(app, kind.key("badge_fill_swatch_0"))
    assert app.color_picker(key=kind.key("badge_fill_pick")).value == "#ffffff"
    assert any("Kontrast napisu plakietki" in w.value for w in app.warning)
    path = job()
    _click(app, kind.key("plan"))
    _click(app, kind.key("confirm"))
    cover = _sent(path)["request"]["values"]["cover"]
    assert cover["title_color"] == "#FD5EA5"
    assert cover["title_halo"] is True
    assert cover["badge_fill"] == "#FFFFFF"
    assert cover["badge_text"] is None


def test_cover_colors_start_from_the_last_cover(book: Path, open_tab: Open) -> None:
    """UI-7c: kolory ustawione w CLI są w kontrolkach, więc okładka z UI ich nie cofa."""
    args = ["cover", str(BOOK_DIR), "--no-color", "--no-select-pages"]
    colors = ["--title-color", "#FD5EA5", "--title-halo", "--badge-fill", "white"]
    assert main([*args, *colors, "--badge-text", "#FD5EA5"]) == ExitCode.OK
    app = open_tab(book_page.COVER_TAB)
    kind = cover_tab.COVER
    for name in ("title_color", "badge_fill", "badge_text"):
        assert app.segmented_control(key=kind.key(name)).value == "pick"
    assert app.color_picker(key=kind.key("title_color_pick")).value == "#fd5ea5"
    assert app.color_picker(key=kind.key("badge_fill_pick")).value == "#ffffff"
    assert app.color_picker(key=kind.key("badge_text_pick")).value == "#fd5ea5"
    assert app.toggle(key=kind.key("title_halo")).value is True


def test_cover_plan_errors_are_in_the_box(book: Path, open_tab: Open) -> None:
    kind = cover_tab.COVER
    app = open_tab(book_page.COVER_TAB)
    app.multiselect(key=kind.key("thumbs")).set_value(["page_01", "page_02"])
    app = _click(app.run(), kind.key("plan"))
    assert any("podaj 3 albo 4 strony" in str(e.value) for e in app.error)
    assert kind.key("confirm") not in _keys(app)


def test_cover_with_color_shows_the_paid_plan(book: Path, open_tab: Open) -> None:
    kind = cover_tab.COVER
    app = _click(open_tab(book_page.COVER_TAB), kind.key("plan"))
    rows = app.table[0].value
    assert "przód" in list(rows["Pozycja"])
    assert "Potwierdź: zrób okładkę za $" in str(app.button(key=kind.key("confirm")).label)


def test_wizard_cover_step_has_the_cover_options(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cover = {"enabled": True, "color": False, "select_pages": False, "title_color": "config"}
    _edit_manifest(lambda data: data["input"].update(cover=cover))
    app = go_to(start_ui(monkeypatch), BOOK_URL)
    app.query_params["book"] = NAME
    app.run()
    assert not app.exception
    kind = wizard.COVER
    assert app.toggle(key=kind.key("color")).value is False  # z parametrów książki
    assert app.toggle(key=kind.key("select")).value is False
    assert app.segmented_control(key=kind.key("title_color")).value == "config"
    assert app.selectbox(key=kind.key("page")).value == cover_tab.AUTO
    app = _click(app, kind.key("plan"))
    assert "bez kosztu" in str(app.button(key=kind.key("confirm")).label)


# --- Strony wstępne ----------------------------------------------------------------------------


def test_front_matter_variants_go_into_the_request(book: Path, open_tab: Open, job: Job) -> None:
    sent = job()
    kind = front_tab.FRONT
    app = open_tab(book_page.FRONT_TAB)
    assert app.text_input(key=kind.key("owner")).value == "Test Owner"
    assert app.toggle(key=kind.key("instructions")).value is False  # z manifestu książki
    app.radio(key=kind.key("first_page")).set_value("title")
    app.segmented_control(key=kind.key("copyright")).set_value("full")
    app.text_input(key=kind.key("owner")).input("Wydawnictwo Testowe")
    app.toggle(key=kind.key("redo")).set_value(True)
    app = _click(app.run(), kind.key("plan"))
    assert app.table[0].value is not None
    assert "Potwierdź: zrób strony wstępne za $" in str(app.button(key=kind.key("confirm")).label)

    _click(app, kind.key("confirm"))
    request = _sent(sent)
    assert request["step"] == "front-matter"
    assert request["request"]["redo"] is True
    values = request["request"]["values"]
    assert values["first_page"] == "title" and values["copyright"] == "full"
    assert values["copyright_owner"] == "Wydawnictwo Testowe"
    assert values["instructions"] is False


def test_front_matter_without_new_images_is_free(book: Path, open_tab: Open) -> None:
    assert main(["front-matter", str(BOOK_DIR)]) == ExitCode.OK  # grafiki stron wstępnych są
    kind = front_tab.FRONT
    app = _click(open_tab(book_page.FRONT_TAB), kind.key("plan"))
    assert kind.free is not None and kind.free in texts(app)
    confirm = app.button(key=kind.key("confirm"))
    assert "bez kosztu" in str(confirm.label) and not confirm.disabled
    app.toggle(key=kind.key("redo")).set_value(True).run()  # zmiana opcji chowa plan
    app = _click(app, kind.key("plan"))
    assert "Potwierdź: zrób strony wstępne za $" in str(app.button(key=kind.key("confirm")).label)


def test_belongs_to_box_only_without_copyright_owner(book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.FRONT_TAB)
    assert front_tab.BELONGS.key("plan") not in _keys(app)  # FR-23: strona 1 w wariantach
    _edit_manifest(lambda data: data["input"].update(copyright_owner=None))
    app = open_tab(book_page.FRONT_TAB)
    assert front_tab.BELONGS.key("plan") in _keys(app)


def test_belongs_to_page_can_be_removed(book: Path, open_tab: Open, job: Job) -> None:
    sent = job({"removed": True})
    _edit_manifest(lambda data: data["input"].update(copyright_owner=None))
    assert open_tab(book_page.FRONT_TAB).button(key=front_tab.BELONGS.key("plan"))
    assert front_tab.REMOVE_KEY not in _keys(open_tab(book_page.FRONT_TAB))
    assert main(["belongs-to", str(BOOK_DIR)]) == ExitCode.OK
    app = _click(open_tab(book_page.FRONT_TAB), front_tab.REMOVE_KEY)
    request = _sent(sent)
    assert request["step"] == "belongs-to-remove"
    assert request["request"]["book"] == str(book)
    until(lambda: not step_panel.step_runner().run_of(book).running)  # type: ignore[union-attr]
    app.run()
    assert "surowa grafika zostaje" in texts(app)


# --- A+ --------------------------------------------------------------------------------------


def test_aplus_needs_the_cover_first(book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.APLUS_TAB)
    text = texts(app)
    assert "A+ Content powstaje po stronach i okładce" in text
    assert "brak gotowej okładki" in text
    assert aplus_tab.APLUS.key("plan") not in _keys(app)


def test_aplus_options_go_into_the_request(aplus_book: Path, open_tab: Open, job: Job) -> None:
    sent = job()
    kind = aplus_tab.APLUS
    app = open_tab(book_page.APLUS_TAB)
    assert app.toggle(key=kind.key("feature_images")).value is False
    assert app.toggle(key=kind.key("color_page")).value is False
    app = _click(app, kind.key("plan"))
    # Teksty i grafiki modułów są aktualne: krok bez wywołań API złoży tylko podgląd.
    assert kind.free is not None and kind.free in texts(app)
    _click(app, kind.key("confirm"))
    request = _sent(sent)
    assert request["step"] == "aplus"
    section = request["request"]["values"]["aplus"]
    assert section["feature_images"] is False and section["color_page"] is False
    assert section["comparison"] is None
    assert section["max_cost"] is None  # limit książki z manifestu (#128)


def test_aplus_layout_goes_into_the_request(aplus_book: Path, open_tab: Open, job: Job) -> None:
    sent = job()
    kind = aplus_tab.APLUS
    app = open_tab(book_page.APLUS_TAB)
    layout = app.segmented_control(key=aplus_tab.LAYOUT_KEY)
    assert layout.value == "classic"
    layout.set_value("banners").run()
    assert kind.key("feature_images") not in {t.key for t in app.toggle}  # opcje kolumn
    app.toggle(key=kind.key("qa")).set_value(False).run()
    app = _click(app, kind.key("plan"))
    assert "tło banerów" in texts(app)
    _click(app, kind.key("confirm"))
    section = _sent(sent)["request"]["values"]["aplus"]
    assert section["layout"] == "banners" and section["feature_images"] is None


def test_banners_book_shows_its_texts_and_preview(
    aplus_book: Path,
    open_tab: Open,
    fake_text_provider: FakeTextProvider,  # noqa: F811
) -> None:
    fake_text_provider.routes["_AplusBannerTexts"] = banner_texts_response()
    assert main(["aplus", str(BOOK_DIR), "--layout", "banners", "--no-qa"]) == ExitCode.OK
    app = open_tab(book_page.APLUS_TAB)
    assert app.segmented_control(key=aplus_tab.LAYOUT_KEY).value == "banners"
    page = app.get("iframe")[0].proto.srcdoc
    assert page.count("<section>") == 3 and "<h3>" not in page  # napisy są na obrazie
    assert 'alt="Dino Fun Awaits.' in page
    app.session_state[aplus_tab.TEXTS_EDIT] = True
    app.run()
    app.text_input(key=aplus_tab.text_key("banner_cover.headline")).input("Roar!")
    app = _click(app, aplus_tab.TEXTS_SAVE)
    saved = yaml.safe_load(TEXTS.read_text(encoding="utf-8"))
    assert saved["banner_cover"]["headline"] == "Roar!"
    assert any("bez napisów z obrazu" in w.value for w in app.warning)


def test_aplus_comparison_offers_published_books(
    aplus_book: Path, open_tab: Open, job: Job
) -> None:
    """FR-28: tabela porównawcza to wybór z opublikowanych książek, ASIN z ich manifestów."""
    for name, asin in (("sprzedana", "B0TEST0002"), ("w_pracy", None)):
        other = BOOK_DIR.parent / name
        other.mkdir()
        data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
        if asin is not None:
            data["published"] = {
                "asin": asin,
                "market": "US",
                "date": "2026-12-01",
                "title": "Dinos",
                "subtitle": "",
                "pages_in_book": 26,
            }
        (other / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    sent = job()
    kind = aplus_tab.APLUS
    app = open_tab(book_page.APLUS_TAB)
    compare = app.multiselect(key=aplus_tab.COMPARE_KEY)
    assert compare.options == ["sprzedana (B0TEST0002)"]
    compare.set_value(["sprzedana"]).run()
    app = _click(app, kind.key("plan"))
    _click(app, kind.key("confirm"))
    books = _sent(sent)["request"]["values"]["aplus"]["comparison"]
    assert [(b["asin"], Path(b["book"]).name) for b in books] == [(None, "sprzedana")]


def _open_texts(open_tab: Open) -> AppTest:
    app = open_tab(book_page.APLUS_TAB)
    app.session_state[aplus_tab.TEXTS_EDIT] = True
    app.run()
    assert not app.exception
    return app


def test_aplus_texts_are_saved_like_a_hand_edit(aplus_book: Path, open_tab: Open) -> None:
    app = _open_texts(open_tab)
    headline = aplus_tab.text_key("header_fan.headline")
    assert app.text_input(key=headline).value == GOOD["header"]["headline"]
    app.text_input(key=headline).input("Trucks and Dinosaurs")
    app.text_area(key=aplus_tab.text_key("overlay_facts.items")).input("one\n\ntwo\n")
    app.text_area(key=aplus_tab.text_key("features.columns.1.body")).input("New body.")
    app = _click(app, aplus_tab.TEXTS_SAVE)
    assert any(str(box.value).startswith("- Zapisano") for box in app.success)

    data = yaml.safe_load(TEXTS.read_text(encoding="utf-8"))
    assert data["header_fan"]["headline"] == "Trucks and Dinosaurs"
    assert data["overlay_facts"]["items"] == ["one", "two"]
    assert data["features"]["columns"][1]["body"] == "New body."
    assert data["features"]["columns"][0] == GOOD["columns"][0]
    # Nowa treść pliku: pola biorą ją, a podgląd pokazuje teksty z poprawkami.
    app.run()
    assert app.text_input(key=headline).value == "Trucks and Dinosaurs"
    assert "Trucks and Dinosaurs" in app.get("iframe")[0].proto.srcdoc


def test_aplus_texts_changed_elsewhere_are_not_overwritten(
    aplus_book: Path, open_tab: Open
) -> None:
    app = _open_texts(open_tab)
    TEXTS.write_text(TEXTS.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    app.text_input(key=aplus_tab.text_key("header_fan.headline")).input("Lost edit")
    app = _click(app, aplus_tab.TEXTS_SAVE)
    assert any("zmienił się od otwarcia strony" in str(e.value) for e in app.error)
    assert "Lost edit" not in TEXTS.read_text(encoding="utf-8")


def test_aplus_preview_for_desktop_and_phone(aplus_book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.APLUS_TAB)
    assert app.segmented_control(key=aplus_tab.VIEW_KEY).value == aplus_tab.DESKTOP
    assert 'class="desktop"' in app.get("iframe")[0].proto.srcdoc
    app.segmented_control(key=aplus_tab.VIEW_KEY).set_value(aplus_tab.PHONE).run()
    assert 'class="phone"' in app.get("iframe")[0].proto.srcdoc


# --- Podgląd A+ bez Streamlita -------------------------------------------------------------------


def test_editor_page_escapes_texts_and_inlines_images(aplus_book: Path) -> None:
    from kdp_studio.services.common import open_book

    info = open_book(BOOK_DIR).manifest.aplus
    assert info is not None
    copy = info.texts.model_copy(deep=True)
    assert copy.header_fan is not None
    copy.header_fan.headline = "<b>Big</b> & bold"
    page = editor_page(info, copy, BOOK_DIR, phone=False)
    assert "&lt;b&gt;Big&lt;/b&gt; &amp; bold" in page and "<b>Big" not in page
    assert 'src="data:image/' in page and 'src="aplus/' not in page
    assert page.count("<section>") == len([m for m in info.modules if not m.skipped])
    assert 'class="box right"' in page
    assert 'class="phone"' in editor_page(info, copy, BOOK_DIR, phone=True)


def test_cover_summary_shows_thumbnail_title_and_palette(book: Path, open_tab: Open) -> None:
    """UI-7a: miniaturka w prawdziwym rozmiarze i 2×, szerokość i kolory tytułu, paleta."""
    assert main(["cover", str(book), "--no-color", "--no-select-pages"]) == 0
    palette = [{"rgb": [120, 180, 240], "share": 0.5}, {"rgb": [210, 35, 40], "share": 0.1}]
    _edit_manifest(lambda data: data["cover"].update(palette=palette, title_width=0.62))
    app = open_tab(book_page.COVER_TAB)
    text = texts(app)
    assert [image.captions for image in app.image][:2] == [["160 px"], ["2×"]]
    assert "Tak okładka wygląda w wynikach wyszukiwania Amazona." in text
    assert "Tytuł zajmuje 62% szerokości przodu. Zalecane co najmniej 70%." in text
    assert "Podtytuł: " in text and "w miniaturze" in text  # FR-31
    html = " ".join(str(h.proto.body) for h in app.get("html"))
    assert "#78B4F0 50%" in html and "Kolory tytułu (z ustawień)" in html
