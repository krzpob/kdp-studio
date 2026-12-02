"""D11: usługi aplikacji wołane bez CLI i mapowanie ich wyjątków na kody wyjścia (§9.3)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from kdp_studio import cli
from kdp_studio.book_input import AplusBookInput, BookInput
from kdp_studio.cli import EXIT_CODES, ExitCode, main
from kdp_studio.config import AplusComparisonBook, AppConfig, load_config
from kdp_studio.pipeline.aplus_models import AplusInfo
from kdp_studio.pipeline.book import LOCK_FILE, BookLock
from kdp_studio.pipeline.manifest import CopyrightPage, CoverInfo, ManifestWriter
from kdp_studio.pipeline.output import LOG_FILE
from kdp_studio.providers.base import ProviderError, TextProvider, VisionProvider
from kdp_studio.providers.fake import FakeImageProvider
from kdp_studio.services.aplus import AplusRequest, aplus_plan, previous_options
from kdp_studio.services.errors import (
    AppError,
    BookBusyError,
    BudgetExceededError,
    DataError,
    ProviderFailedError,
)
from kdp_studio.services.finalize import FinalizeRequest, finalize_book
from kdp_studio.services.images import ImagesRequest, images_book, images_plan
from kdp_studio.services.price import PriceRequest, check_price, parse_price, price_book
from kdp_studio.services.providers import ProviderFactory
from kdp_studio.services.state import book_list, book_names, book_state, recent_events
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

PAGES = 12


@pytest.fixture
def progress() -> RecordedProgress:
    return RecordedProgress()


@pytest.fixture
def book(capsys: pytest.CaptureFixture[str]) -> Path:
    """Gotowa książka z `generate`; jej komunikaty nie liczą się do testu."""
    assert main([*BASE, "--pages", str(PAGES)]) == ExitCode.OK
    capsys.readouterr()
    return BOOK_DIR


def _log(book: Path) -> list[dict[str, object]]:
    lines = (book / LOG_FILE).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


# --- Wyjątki → kody wyjścia ------------------------------------------------------------------


def test_every_app_error_has_an_exit_code() -> None:
    assert set(EXIT_CODES) == set(AppError.__subclasses__())


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (DataError, 1),
        (BookBusyError, 1),
        (BudgetExceededError, 3),
        (ProviderFailedError, 4),
    ],
)
def test_main_maps_app_errors(
    error: type[AppError],
    code: int,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: object) -> None:
        raise error(["pierwszy problem", "drugi problem"])

    monkeypatch.setattr(cli, "finalize_book", fail)
    assert main(["finalize", "ksiazka"]) == code
    out, err = capsys.readouterr()
    assert (out, err) == ("", "Błąd: pierwszy problem\nBłąd: drugi problem\n")


# --- finalize --------------------------------------------------------------------------------


def test_finalize_reports_through_the_port_only(
    book: Path, progress: RecordedProgress, capsys: pytest.CaptureFixture[str]
) -> None:
    for page in ("page_02", "page_05"):
        (book / f"{page}.png").unlink()

    result = finalize_book(load_config(), FinalizeRequest(book=book), progress)

    assert result.complete and result.status == "completed"
    assert (result.pages_ok, result.missing, result.failed_front) == (PAGES, [], [])
    assert result.interior is not None and result.interior.pages == 26
    assert progress.steps == ["start finalize", "koniec finalize"]
    assert progress.tracked == [("Obróbka", 2, 2)]
    assert any(line.startswith("[2/2] page_05: ok") for line in progress.infos)
    assert capsys.readouterr() == ("", "")
    assert not (book / LOCK_FILE).exists()


def test_finalize_result_names_missing_pages(book: Path, progress: RecordedProgress) -> None:
    (book / "raw" / "page_03.png").write_bytes(b"to nie jest PNG")

    result = finalize_book(load_config(), FinalizeRequest(book=book), progress)

    assert not result.complete and result.status == "partial"
    assert (result.pages_ok, result.missing) == (PAGES - 1, ["page_03"])
    assert result.interior is None
    assert any("brakujące strony: page_03" in line for line in progress.warnings)
    logged = [e["message"] for e in _log(book) if e["event"] == "warning"]
    assert set(progress.warnings) <= set(logged)


def test_finalize_changes_sides_only_when_asked(book: Path, progress: RecordedProgress) -> None:
    config = load_config()
    assert config.settings.interior.single_sided  # domyślnie odwrotnie niż książka niżej
    double = FinalizeRequest(book=book, values=BookInput(single_sided=False))
    finalize_book(config, double, progress)
    assert not book_state(book).manifest.input.single_sided

    finalize_book(config, FinalizeRequest(book=book), progress)
    assert not book_state(book).manifest.input.single_sided


def test_finalize_error_is_in_the_book_log(book: Path, progress: RecordedProgress) -> None:
    (book / "ideas.json").unlink()
    with pytest.raises(DataError) as error:
        finalize_book(load_config(), FinalizeRequest(book=book), progress)
    assert "ideas.json" in error.value.errors[0]
    assert progress.steps == ["start finalize"]
    events = [(e["event"], e.get("outcome"), e.get("message")) for e in _log(book)[-2:]]
    assert events == [("step_end", "error", None), ("error", None, error.value.errors[0])]
    assert not (book / LOCK_FILE).exists()


def test_finalize_busy_book_keeps_the_other_lock(book: Path, progress: RecordedProgress) -> None:
    with BookLock(book):
        with pytest.raises(BookBusyError):
            finalize_book(load_config(), FinalizeRequest(book=book), progress)
        assert (book / LOCK_FILE).exists()
    assert progress.steps == []


# --- price -----------------------------------------------------------------------------------


def test_price_messages_use_the_name_from_the_request(
    book: Path, progress: RecordedProgress
) -> None:
    names = {"price": "Twoja cena"}
    request = PriceRequest(book=book, names=names, price=parse_price(" 12,99 "))
    rows = check_price(load_config(), request, progress).markets[0].quote.rows
    assert [row.price for row in rows if row.label == "Twoja cena"] == [Decimal("12.99")]

    with pytest.raises(DataError, match="Twoja cena 3 USD: poniżej"):
        check_price(load_config(), PriceRequest(book=book, names=names, price=Decimal(3)), progress)
    for text in ("abc", "0", "-1", "NaN", "Infinity"):
        with pytest.raises(DataError, match=f"^Twoja cena: '{text}' to nie jest cena"):
            parse_price(text, "Twoja cena")


def test_price_of_planned_book_is_structured(
    repo_config: AppConfig, progress: RecordedProgress, capsys: pytest.CaptureFixture[str]
) -> None:
    values = BookInput(format="letter", pages=30, instructions=False)
    request = PriceRequest(values=values, markets=["us", " PL", "US"])

    result = check_price(repo_config, request, progress)

    assert (result.images, result.single_sided, result.book_cost_usd) == (30, True, None)
    us, pl = result.markets
    assert (us.quote.market, pl.quote.market) == ("US", "PL")
    assert (us.quote.cost_display, us.quote.min_price) == (Decimal("2.84"), Decimal("5.68"))
    assert us.fixed_cost and us.extra_images == 24 and us.note is not None
    assert (us.vat, pl.vat) == (False, True)
    assert us.payback is None  # książki jeszcze nie ma, więc nie ma kosztu do zwrotu
    assert capsys.readouterr() == ("", "")


def test_price_defaults_come_from_settings(
    repo_config: AppConfig, progress: RecordedProgress
) -> None:
    result = check_price(repo_config, PriceRequest(), progress)
    assert result.images == 30
    assert [m.quote.market for m in result.markets] == [repo_config.settings.default_market]


@pytest.mark.parametrize(
    ("markets", "given"), [([], "''"), (["", ""], "','"), (["xx", "US", "YY"], "'XX, YY'")]
)
def test_price_rejects_unknown_or_empty_markets(
    markets: list[str], given: str, repo_config: AppConfig, progress: RecordedProgress
) -> None:
    with pytest.raises(DataError, match=f"^--market: nieznany rynek {given}"):
        check_price(repo_config, PriceRequest(markets=markets), progress)


def test_price_of_finished_book(book: Path, progress: RecordedProgress) -> None:
    config = load_config()
    # Trzy miejsca po przecinku: wiersz tabeli ma 13.00, a zwrot liczy się od podanej ceny.
    request = PriceRequest(book=book, price=Decimal("12.999"))
    result = check_price(config, request, progress)
    payback = result.markets[0].payback
    assert result.images == PAGES
    assert result.book_cost_usd == book_state(book).manifest.cost_usd
    assert payback is not None and (payback.copies, payback.price) == (1, Decimal("12.999"))

    named = PriceRequest(
        book=book, values=BookInput(pages=40, format="square"), names={"pages": "Liczba grafik"}
    )
    with pytest.raises(DataError, match=r"^--format, Liczba grafik: dla gotowej książki"):
        check_price(config, named, progress)


def _forget_price(book: Path) -> None:
    writer = ManifestWriter.load(book)
    writer.manifest.pricing = None
    writer.save()


def _events(book: Path, event: str) -> list[dict[str, object]]:
    return [line for line in _log(book) if line["event"] == event]


def test_price_book_saves_the_same_section_as_finalize(
    book: Path, progress: RecordedProgress
) -> None:
    config = load_config()
    saved = book_state(book).manifest.pricing
    assert saved is not None
    _forget_price(book)

    # Cena z żądania służy tylko do sprawdzenia, więc nie zmienia tego, co się zapisuje.
    request = PriceRequest(book=book, markets=["PL", "US"], price=Decimal(60))
    assert len(price_book(config, request, progress).markets) == 2

    pricing = book_state(book).manifest.pricing
    assert pricing is not None
    assert pricing.model_copy(update={"created_at": saved.created_at}) == saved
    assert progress.infos == [f"Cenę na rynku US zapisano w {book / 'manifest.json'}."]
    assert _events(book, "pricing_saved")[-1]["min_price"] == "5.68"
    assert not (book / LOCK_FILE).exists()

    finalize_book(config, FinalizeRequest(book=book), progress)
    assert book_state(book).manifest.pricing == pricing  # aktualna, też z datą `created_at`


def test_check_price_saves_nothing(book: Path, progress: RecordedProgress) -> None:
    _forget_price(book)
    before = (book / "manifest.json").read_bytes(), (book / LOG_FILE).read_bytes()
    check_price(load_config(), PriceRequest(book=book), progress)
    assert ((book / "manifest.json").read_bytes(), (book / LOG_FILE).read_bytes()) == before


def test_price_book_replaces_only_an_outdated_price(book: Path, progress: RecordedProgress) -> None:
    config = load_config()
    before = (book / "manifest.json").read_bytes(), (book / LOG_FILE).read_bytes()
    with BookLock(book):  # nic do zapisania, więc zajęta książka nie przeszkadza
        price_book(config, PriceRequest(book=book), progress)
    assert ((book / "manifest.json").read_bytes(), (book / LOG_FILE).read_bytes()) == before
    assert progress.infos == progress.warnings == []

    writer = ManifestWriter.load(book)
    assert writer.manifest.pricing is not None
    writer.manifest.pricing.printing_cost = Decimal("1.00")  # jak ze starych tabel KDP
    writer.save()
    price_book(config, PriceRequest(book=book), progress)
    pricing = book_state(book).manifest.pricing
    assert pricing is not None and pricing.printing_cost == Decimal("2.84")


def test_price_book_saves_only_the_market_of_the_book(
    book: Path, progress: RecordedProgress
) -> None:
    _forget_price(book)
    result = price_book(load_config(), PriceRequest(book=book, markets=["PL", "DE"]), progress)
    assert [item.quote.market for item in result.markets] == ["PL", "DE"]
    assert book_state(book).manifest.pricing is None
    assert progress.infos == [
        "Ceny nie zapisano: manifest ma miejsce tylko na cenę na rynku książki (US), "
        "a wybrano PL, DE."
    ]


def test_price_book_of_busy_book_only_warns(book: Path, progress: RecordedProgress) -> None:
    _forget_price(book)
    before = (book / "manifest.json").read_bytes()
    with BookLock(book):
        result = price_book(load_config(), PriceRequest(book=book), progress)
        assert (book / LOCK_FILE).exists()
    assert result.markets[0].quote.min_price == Decimal("5.68")
    assert (book / "manifest.json").read_bytes() == before
    assert [w.startswith("ceny nie zapisano: katalog ") for w in progress.warnings] == [True]
    assert progress.infos == []


def test_price_book_keeps_changes_made_just_before_the_lock(
    book: Path, progress: RecordedProgress, monkeypatch: pytest.MonkeyPatch
) -> None:
    _forget_price(book)
    acquire = BookLock.acquire

    def other_step_first(lock: BookLock) -> None:
        writer = ManifestWriter.load(book)
        writer.manifest.cost_usd = 4.5
        writer.manifest.input.single_sided = False
        writer.save()
        acquire(lock)

    monkeypatch.setattr(BookLock, "acquire", other_step_first)
    price_book(load_config(), PriceRequest(book=book), progress)

    manifest = book_state(book).manifest
    assert manifest.cost_usd == 4.5 and manifest.pricing is not None
    assert manifest.pricing.pages_in_book == PAGES + 2  # już dwustronna


def test_price_book_that_cannot_be_saved_only_warns(
    book: Path, progress: RecordedProgress, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_only(writer: ManifestWriter) -> None:
        raise PermissionError("brak prawa zapisu")

    _forget_price(book)
    monkeypatch.setattr(ManifestWriter, "save", read_only)
    result = price_book(load_config(), PriceRequest(book=book), progress)
    assert result.markets and progress.infos == []
    assert progress.warnings == ["ceny nie zapisano: brak prawa zapisu"]
    assert not (book / LOCK_FILE).exists()


def test_planned_price_creates_no_files(
    repo_config: AppConfig, progress: RecordedProgress, tmp_path: Path
) -> None:
    before = sorted(tmp_path.rglob("*"))
    price_book(repo_config, PriceRequest(), progress)
    assert sorted(tmp_path.rglob("*")) == before
    assert progress.infos == []


# --- Stan książki ----------------------------------------------------------------------------


def test_book_state_joins_manifest_ideas_and_files(book: Path) -> None:
    (book / "page_02.png").unlink()
    (book / "raw" / "page_03.png").unlink()
    before = {path: path.stat().st_mtime_ns for path in book.rglob("*")}

    state = book_state(book)

    assert state.path == book and not state.busy
    assert state.manifest.status == "completed"
    assert state.ideas is not None and state.ideas_errors == []
    assert state.interior == book / "interior.pdf"
    first, second, third = state.pages[:3]
    assert first.idea is not None and first.idea.id == first.info.idea_id
    assert (first.raw, first.final) == (book / "raw" / "page_01.png", book / "page_01.png")
    assert (second.final, third.raw) == (None, None)
    assert {path: path.stat().st_mtime_ns for path in book.rglob("*")} == before  # tylko odczyt


def test_book_state_during_another_run(book: Path) -> None:
    with BookLock(book):
        assert book_state(book).busy


def test_book_state_survives_broken_ideas(book: Path) -> None:
    (book / "ideas.json").write_text("{", encoding="utf-8")
    state = book_state(book)
    assert state.ideas is None and "ideas.json" in state.ideas_errors[0]
    assert len(state.pages) == PAGES and all(page.idea is None for page in state.pages)


def test_book_state_without_a_valid_manifest(book: Path, tmp_path: Path) -> None:
    (book / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(DataError, match="niepoprawny"):
        book_state(book)
    with pytest.raises(DataError, match="to nie jest katalog książki"):
        book_state(tmp_path / "nie-ma")
    assert not (tmp_path / "nie-ma").exists()


def test_book_state_has_front_pages_and_files(book: Path) -> None:
    writer = ManifestWriter.load(book)
    writer.set_copyright(
        CopyrightPage(name="front_test", language="en", variant="short", owner="Jan", year=2026)
    )
    (page,) = book_state(book).front[-1:]
    assert (page.info.name, page.raw, page.final) == ("front_test", None, None)

    (book / "front_test.png").write_bytes(b"png")
    state = book_state(book)
    assert state.front[-1].final == book / "front_test.png"
    assert state.file("canva.md") == book / "canva.md"
    assert state.file("nie-ma.md") is None and state.file(None) is None


def test_book_state_collects_manifest_warnings(book: Path) -> None:
    assert book_state(book).warnings == []
    writer = ManifestWriter.load(book)
    manifest = writer.manifest
    manifest.error = "przekroczony limit"
    manifest.pages[1].error = "moderation_blocked"
    manifest.cover = CoverInfo.model_validate(
        {
            "status": "qa_failed",
            "geometry": {},
            "front_page": "page_01",
            "thumbnails": [],
            "selection": "default",
            "title": "Tytuł",
            "subtitle": "",
            "spine_text": False,
            "qa": {"pass": False, "issues": [{"criterion": "text", "detail": "napis"}]},
            "warnings": ["zmiana kolorów"],
        }
    )
    writer.save()
    assert book_state(book).warnings == [
        "przekroczony limit",
        "page_02: moderation_blocked",
        "okładka: odrzucona przez QA (text: napis)",
        "okładka: zmiana kolorów",
    ]


def test_book_names_lists_dirs_with_a_manifest(book: Path, tmp_path: Path) -> None:
    broken = book.parent / "a_uszkodzona"
    broken.mkdir()
    (broken / "manifest.json").write_text("{", encoding="utf-8")
    (book.parent / "inny_katalog").mkdir()
    (book.parent / "plik.png").write_bytes(b"")
    assert book_names(book.parent) == ["a_uszkodzona", book.name]
    assert book_names(tmp_path / "nie-ma") == []


def test_book_list_survives_broken_manifests(
    book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, content in {"a": b"{", "b": b"\xff\xfe", "c": b"{}"}.items():
        (book.parent / name).mkdir()
        (book.parent / name / "manifest.json").write_bytes(content)
    with BookLock(book):
        *broken, good = book_list(book.parent)

    assert [summary.name for summary in broken] == ["a", "b", "c"]
    for summary in broken:
        assert summary.manifest is None and not summary.busy
        assert "niepoprawny" in summary.errors[0]
    assert (good.name, good.busy, good.errors) == (book.name, True, [])
    assert good.manifest == book_state(book).manifest
    assert book_list(tmp_path / "nie-ma") == []

    def denied(path: Path) -> bytes:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(Path, "read_bytes", denied)
    errors = [summary.errors[0] for summary in book_list(book.parent)]
    assert len(errors) == 4 and all("nie można odczytać" in error for error in errors)


def test_recent_events_are_newest_first(book: Path) -> None:
    logged = _log(book)
    with (book / LOG_FILE).open("a", encoding="utf-8") as log:
        log.write('"tekst"\n{"ts": "2026-11-30T12:0')  # zły wiersz i wiersz w trakcie zapisu

    events = recent_events(book, limit=4)

    assert [e.event for e in events] == [logged[-1]["event"], logged[-2]["event"]]
    newest = events[0]
    assert (newest.time, newest.level) == (logged[-1]["ts"], logged[-1]["level"])
    assert newest.fields["command"] == "generate"
    assert not {"ts", "level", "event", "logger"} & set(newest.fields)

    (book / LOG_FILE).unlink()
    assert recent_events(book, limit=4) == []


# --- images i aplus (FR-17, FR-24; UI-4) -----------------------------------------------------


def _factory(images: FakeImageProvider) -> ProviderFactory:
    def no_vision(provider: str, model: str) -> VisionProvider:
        raise AssertionError("bez QA model z wizją nie powinien powstać")

    def no_text(provider: str, model: str) -> TextProvider:
        raise AssertionError("krok grafik nie woła modelu tekstu")

    return ProviderFactory(text=no_text, image=lambda p, m: images, vision=no_vision)


def test_images_redo_reports_through_the_port_only(
    book: Path, progress: RecordedProgress, capsys: pytest.CaptureFixture[str]
) -> None:
    images = FakeImageProvider()
    request = ImagesRequest(book=book, redo=["3", "page_05"])
    result = images_book(load_config(), request, progress, _factory(images))
    assert capsys.readouterr() == ("", "")
    assert (result.planned, result.ok, result.failed) == (["page_03", "page_05"],) * 2 + ([],)
    assert result.complete and result.cost_usd > 0
    assert len(images.requests) == 2
    assert progress.steps == ["start images", "koniec images"]
    assert progress.tracked == [("Grafiki", 2, 2)]
    assert ManifestWriter.load(book).manifest.pages[2].status == "raw_ok"


def test_images_unknown_redo_page_is_a_data_error(book: Path, progress: RecordedProgress) -> None:
    request = ImagesRequest(book=book, redo=["99"])
    with pytest.raises(DataError, match="--redo: nie ma stron 99"):
        images_book(load_config(), request, progress, _factory(FakeImageProvider()))


def test_images_plan_writes_nothing(book: Path) -> None:
    before = {p: p.read_bytes() for p in book.rglob("*") if p.is_file()}
    plan = images_plan(load_config(), ImagesRequest(book=book, redo=["page_02"]))
    assert [item.name for item in plan.items] == ["page_02"]
    assert plan.api_calls and plan.limit_usd > 0
    assert {p: p.read_bytes() for p in book.rglob("*") if p.is_file()} == before


def test_images_fatal_error_is_raised_after_the_manifest(
    book: Path, progress: RecordedProgress
) -> None:
    images = FakeImageProvider(fail=lambda req: ProviderError("zły klucz", fatal=True))
    request = ImagesRequest(book=book, redo=["3"])
    with pytest.raises(ProviderFailedError) as error:
        images_book(load_config(), request, progress, _factory(images))
    assert error.value.errors[0] == "zły klucz"
    assert "kdp-studio images" in error.value.errors[1]
    assert ManifestWriter.load(book).manifest.status == "failed"
    assert not (book / LOCK_FILE).exists()


def test_images_over_the_limit_before_any_call(book: Path, progress: RecordedProgress) -> None:
    images = FakeImageProvider()
    request = ImagesRequest(book=book, redo=["3"], values=BookInput(max_cost=0.0001))
    with pytest.raises(BudgetExceededError):
        images_book(load_config(), request, progress, _factory(images))
    assert images.requests == []


def test_aplus_previous_options_come_from_the_manifest(book: Path) -> None:
    manifest = ManifestWriter.load(book).manifest
    assert previous_options(manifest) == AplusBookInput()
    manifest.aplus = AplusInfo.model_validate(
        {
            "created_at": "2026-12-02T10:00:00Z",
            "modules": [],
            "color_page": {
                "page": "page_01",
                "prompt": "colour it",
                "raw": "aplus/raw/page_01_color.png",
                "page_sha256": "0" * 64,
                "model": "fake-image",
                "quality": "medium",
            },
            "chart": [
                {"asin": None, "book": str(book), "title": "Ta", "rows": {}},
                {"asin": "B0ABCDEFGH", "book": "output/inna", "title": "Inna", "rows": {}},
            ],
        }
    )
    options = previous_options(manifest)
    assert options.color_page is True
    assert options.comparison == [AplusComparisonBook(asin="B0ABCDEFGH", book="output/inna")]


def test_aplus_needs_a_cover(book: Path, progress: RecordedProgress) -> None:
    with pytest.raises(DataError):
        aplus_plan(load_config(), AplusRequest(book=book, redo_features=[1]), progress)
