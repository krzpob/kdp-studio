"""FR-25, UI-4: wygeneruj ponownie zaznaczone strony i kolumny A+ w `AppTest`.

Plan i koszt liczy usługa w procesie strony, bez wywołań API; płatny krok startuje dopiero
po potwierdzeniu. Proces kroku jest tu fałszywy (`records`): zapisuje żądanie, które dostał.
Prawdziwy krok przez przeglądarkę sprawdza scenariusz `@ui` (NFR-14). Wymaga dodatku `ui`.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.book import BookLock
from kdp_studio.pipeline.manifest import MANIFEST_FILE
from kdp_studio.pipeline.output import REJECTED_DIR
from kdp_studio.services.common import open_book
from kdp_studio.services.state import book_state, tries
from tests.fake_step import records, until
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

pytest.importorskip("streamlit", reason="wymaga dodatku ui: uv sync --extra ui")

from streamlit.testing.v1 import AppTest

from kdp_studio.ui import book_page, redo, step_panel
from kdp_studio.ui.step_runner import StepRunner
from tests.ui_app import BOOK_URL, go_to, start_ui, texts

PAGES = 24
NAME = BOOK_DIR.name
Open = Callable[[str], AppTest]
RESULT = {
    "status": "completed",
    "planned": ["page_03"],
    "ok": ["page_03"],
    "failed": [],
    "rejected": 1,
    "cost_usd": 0.05,
}


@pytest.fixture
def book() -> Path:
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    return BOOK_DIR.resolve()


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
def job(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Plik z żądaniem, które UI wysłało procesowi kroku."""
    path = tmp_path / "job.json"
    runner = StepRunner(records(path, {"event": "result", "data": RESULT}))
    for module in (step_panel, book_page, redo):
        monkeypatch.setattr(module, "step_runner", lambda: runner)
    yield path
    run = runner.run_of(BOOK_DIR.resolve())
    if run is not None:
        run.wait(30)


def _select(app: AppTest, kind: redo.RedoKind, items: Sequence[str]) -> AppTest:
    for item in items:
        app.checkbox(key=kind.item(item)).check()
    app.run()
    assert not app.exception
    return app


def _click(app: AppTest, key: str) -> AppTest:
    app.button(key=key).click().run()
    assert not app.exception
    return app


def _keys(app: AppTest) -> set[str]:
    return {str(button.key) for button in app.button}


def _expanders(app: AppTest) -> list[str]:
    return [e.label for e in app.expander if e.label != "Dodaj strony"]  # UI-11


def _files(book: Path) -> dict[str, bytes]:
    return {str(p.relative_to(book)): p.read_bytes() for p in book.rglob("*") if p.is_file()}


# --- Strony ----------------------------------------------------------------------------------


def test_nothing_selected_means_no_plan(book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.PAGES_TAB)
    assert len(app.checkbox) == PAGES
    assert "Zaznacz strony do ponownego wygenerowania" in texts(app)
    assert redo.PAGES.key("plan") not in _keys(app)


def test_plan_and_cost_before_anything_starts(book: Path, open_tab: Open, job: Path) -> None:
    before = _files(book)
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03", "page_05"])
    text = texts(app)
    assert "Wygeneruj ponownie: 2 strony" in text and "page_03, page_05" in text
    assert redo.PAGES.key("confirm") not in _keys(app)  # najpierw plan

    app = _click(app, redo.PAGES.key("plan"))
    rows = app.table[0].value
    assert list(rows["Pozycja"]) == ["page_03", "page_05"]
    assert set(rows["Powód"]) == {"action: regenerate"}
    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Limit książki"] == "$5.00"
    assert metrics["Szacowany koszt"].startswith("$")
    assert "Potwierdź: wygeneruj za $" in str(app.button(key=redo.PAGES.key("confirm")).label)
    assert _files(book) == before  # plan niczego nie zapisuje
    assert not job.exists()

    app = _click(app, redo.PAGES.key("confirm"))
    until(lambda: job.is_file() and bool(job.read_text(encoding="utf-8")))
    sent = json.loads(job.read_text(encoding="utf-8"))
    assert sent["step"] == "images"
    request = sent["request"]
    assert request["redo"] == ["page_03", "page_05"]
    assert request["book"] == str(book)
    assert request["values"]["qa"] is False
    assert request["values"]["image_quality"] == open_book(book).manifest.providers.image.quality
    # Wybór znika: kolejne kliknięcie nie powtórzy płatnego kroku.
    assert not any(box.value for box in app.checkbox)


def test_changed_selection_hides_the_old_plan(book: Path, open_tab: Open) -> None:
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app = _click(app, redo.PAGES.key("plan"))
    assert redo.PAGES.key("confirm") in _keys(app)

    app = _select(app, redo.PAGES, ["page_04"])
    assert redo.PAGES.key("confirm") not in _keys(app)
    assert redo.PAGES.key("plan") in _keys(app)

    app = _click(app, redo.PAGES.key("plan"))
    assert list(app.table[0].value["Pozycja"]) == ["page_03", "page_04"]
    app = _click(app, redo.PAGES.key("cancel"))
    assert redo.PAGES.key("confirm") not in _keys(app)


def test_plan_click_during_a_selection_change_plans_the_new_selection(
    book: Path, open_tab: Open
) -> None:
    """Kliknięcie „Pokaż plan” w trakcie odświeżania po zaznaczeniu strony (scenariusz @ui
    w CI): plan dotyczy tego, co jest zaznaczone, a nie stanu z chwili rysowania przycisku."""
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app.button(key=redo.PAGES.key("plan")).click()
    app.checkbox(key=redo.PAGES.item("page_04")).check()
    app.run()
    assert not app.exception
    assert redo.PAGES.key("confirm") in _keys(app)
    assert list(app.table[0].value["Pozycja"]) == ["page_03", "page_04"]


def test_quality_and_qa_change_the_plan(book: Path, open_tab: Open) -> None:
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app.toggle(key=redo.PAGES.key("qa")).set_value(True)
    app.segmented_control(key=redo.PAGES.key("quality")).set_value("high")
    app = _click(app.run(), redo.PAGES.key("plan"))
    calls = app.table[0].value["Wywołania"].iloc[0]
    assert "oceny modelem z wizją 1 (do" in calls  # ponowienia QA to górna granica


def test_limit_reached_blocks_the_step(book: Path, open_tab: Open) -> None:
    writer = open_book(book)
    writer.manifest.cost_usd = 5.0
    writer.save()
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app = _click(app, redo.PAGES.key("plan"))
    assert app.button(key=redo.PAGES.key("confirm")).disabled
    assert "wydała już swój limit kosztu" in texts(app)


def test_gallery_plan_takes_the_limit_from_the_book(book: Path, open_tab: Open) -> None:
    """#128: ramka UI-4 nie podaje limitu, więc obowiązuje limit z manifestu książki."""
    writer = open_book(book)
    writer.manifest.input.max_cost = 7.0
    writer.save()
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app = _click(app, redo.PAGES.key("plan"))
    assert {m.label: m.value for m in app.metric}["Limit książki"] == "$7.00"


def test_raised_limit_unblocks_the_step(book: Path, open_tab: Open) -> None:
    """#128: pod komunikatem o wyczerpanym limicie jest pole, które go podnosi."""
    writer = open_book(book)
    writer.manifest.cost_usd = 5.0
    writer.save()
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app = _click(app, redo.PAGES.key("plan"))
    field = redo.PAGES.key("limit")
    app.number_input(key=f"{field}_value").set_value(9.0)
    app = _click(app.run(), f"{field}_save")  # plan już nie blokuje, więc pole znika
    assert field + "_value" not in {str(n.key) for n in app.number_input}
    assert open_book(book).manifest.input.max_cost == 9.0
    assert not app.button(key=redo.PAGES.key("confirm")).disabled
    assert {m.label: m.value for m in app.metric}["Limit książki"] == "$9.00"


def test_book_limit_in_the_header(book: Path, open_tab: Open) -> None:
    app = open_tab(book_page.PAGES_TAB)
    assert {m.label: m.value for m in app.metric}["Limit kosztu"] == "$5.00"
    app.number_input(key="book_limit_value").set_value(6.5)
    app = _click(app.run(), "book_limit_save")
    assert open_book(book).manifest.input.max_cost == 6.5
    assert {m.label: m.value for m in app.metric}["Limit kosztu"] == "$6.50"
    with BookLock(book):  # w trakcie kroku limitu nie da się zmienić
        app.run()
        assert app.button(key="book_limit_save").disabled


def test_plan_errors_are_on_the_page(book: Path, open_tab: Open) -> None:
    (book / "ideas.json").write_text("{", encoding="utf-8")
    app = _select(open_tab(book_page.PAGES_TAB), redo.PAGES, ["page_03"])
    app = _click(app, redo.PAGES.key("plan"))
    assert app.error and redo.PAGES.key("confirm") not in _keys(app)


def test_busy_book_cannot_be_selected(book: Path, open_tab: Open) -> None:
    with BookLock(book):
        app = open_tab(book_page.PAGES_TAB)
        assert all(box.disabled for box in app.checkbox)


def test_rejected_tries_are_next_to_the_page(book: Path, open_tab: Open) -> None:
    rejected = book / REJECTED_DIR
    rejected.mkdir()
    raw = book / "raw" / "page_03.png"
    for attempt in (1, 2, 10):
        (rejected / f"page_03_try{attempt}.png").write_bytes(raw.read_bytes())
    assert [p.name for p in tries(rejected, "page_03")] == [
        "page_03_try1.png",
        "page_03_try2.png",
        "page_03_try10.png",
    ]
    app = open_tab(book_page.PAGES_TAB)
    assert _expanders(app) == ["Próby odrzucone przez QA: 3"]


# --- Kolumny A+ ------------------------------------------------------------------------------


def _feature_images(book: Path) -> None:
    """Wpis A+ z grafikami dwóch kolumn, jak po `aplus --feature-images`."""
    manifest = json.loads((book / MANIFEST_FILE).read_text(encoding="utf-8"))
    raw = book / "aplus" / "raw"
    raw.mkdir(parents=True)
    entries: list[dict[str, Any]] = []
    for column in (1, 2):
        (raw / f"features_{column}.png").write_bytes((book / "raw" / "page_01.png").read_bytes())
        entries.append(
            {
                "column": column,
                "theme": "gift",
                "page": f"page_0{column}",
                "prompt": "hands holding a book",
                "raw": f"aplus/raw/features_{column}.png",
                "inputs_sha256": "0" * 64,
                "model": "fake-image",
                "quality": "medium",
            }
        )
    manifest["aplus"] = {
        "created_at": "2026-12-02T10:00:00Z",
        "modules": [],
        "feature_images": entries,
    }
    (book / MANIFEST_FILE).write_text(json.dumps(manifest), encoding="utf-8")


def test_feature_columns_with_their_old_images(book: Path, open_tab: Open, job: Path) -> None:
    _feature_images(book)
    rejected = book / "aplus" / REJECTED_DIR
    rejected.mkdir()
    (rejected / "features_2_try1.png").write_bytes((book / "raw" / "page_01.png").read_bytes())
    state = book_state(book)
    assert [len(f.rejected) for f in state.features] == [0, 1]

    app = open_tab(book_page.APLUS_TAB)
    text = texts(app)
    assert "Kolumna 1" in text and "Kolumna 2" in text
    assert _expanders(app) == ["Wcześniejsze i odrzucone grafiki: 1"]
    app = _select(app, redo.FEATURES, ["2"])
    assert "Wygeneruj ponownie: 1 kolumnę" in texts(app)
    # Książka bez okładki: plan mówi dlaczego, a krok nie startuje.
    app = _click(app, redo.FEATURES.key("plan"))
    assert app.error and redo.FEATURES.key("confirm") not in _keys(app)
    assert not job.exists()
