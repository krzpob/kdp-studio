"""FR-29: kopia książki na rynek o innym języku (`kdp-studio market-copy`)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, load_config
from kdp_studio.pipeline.aplus_models import (
    AplusCopy,
    ColumnCopy,
    FeaturesCopy,
    HeaderCopy,
    OverlayCopy,
)
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.pipeline.ideas import _LLMBook
from kdp_studio.pipeline.manifest import Manifest
from kdp_studio.pipeline.market_copy import (
    MarketCopyWriter,
    aplus_fields,
    market_copy_prompts,
    translated_copy,
)
from kdp_studio.providers.base import ImageRequest, ProviderError
from kdp_studio.providers.fake import FakeTextProvider, FakeVisionProvider
from kdp_studio.providers.saved import SavedImages
from kdp_studio.services.market_copy import copy_markets
from tests.conftest import CoverVision, llm_ideas_response, market_copy_response
from tests.test_aplus import GOOD, _fake_images
from tests.test_cli import BASE, BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)
from tests.test_cover_front import ColoringProvider

ARG = str(BOOK_DIR)
COPY = BOOK_DIR.with_name(f"{BOOK_DIR.name}_de")
DE = ["market-copy", ARG, "--market", "DE"]


def _json(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _manifest(book: Path = COPY) -> dict[str, Any]:
    return _json(book / "manifest.json")


def _files(book: Path) -> dict[str, bytes]:
    return {p.relative_to(book).as_posix(): p.read_bytes() for p in book.rglob("*") if p.is_file()}


def _copy_calls(provider: FakeTextProvider) -> list[Any]:
    return [c for c in provider.calls if c.schema.__name__ == "_LLMMarketCopy"]


def _no_image_model(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(name: str, model: str) -> Any:
        raise AssertionError("kopia nie może użyć modelu obrazu ani z wizją")

    monkeypatch.setattr(cli, "create_image_provider", fail)
    monkeypatch.setattr(cli, "create_vision_provider", fail)


@pytest.fixture
def text(fake_text_provider: FakeTextProvider) -> FakeTextProvider:  # noqa: F811
    fake_text_provider.routes["_AplusTexts"] = GOOD
    return fake_text_provider


@pytest.fixture
def book(
    monkeypatch: pytest.MonkeyPatch, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> Path:
    """Gotowa książka z pokolorowaną okładką; potem żaden model obrazu nie jest dostępny."""
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*BASE, "--pages", "12"]) == ExitCode.OK
    vision = FakeVisionProvider(CoverVision())
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: ColoringProvider())
    assert main(["cover", ARG, "--no-select-pages"]) == ExitCode.OK
    _no_image_model(monkeypatch)
    capsys.readouterr()
    return BOOK_DIR


# --- Cała kopia ------------------------------------------------------------------------------


def test_copy_has_the_same_pages_and_new_texts(book: Path, text: FakeTextProvider) -> None:
    before = _files(book)
    assert main(DE) == ExitCode.OK
    assert _files(book) == before  # oryginał tylko do odczytu
    assert len(_copy_calls(text)) == 1

    copied = _files(COPY)
    for name, data in before.items():
        if name.startswith(("page_", "raw/page_", "svg/page_")):
            assert copied[name] == data, name
    source, manifest = _manifest(book), _manifest()
    assert manifest["status"] == "completed"
    assert [p["status"] for p in manifest["pages"]] == ["ok"] * 12
    assert [p["raw_sha256"] for p in manifest["pages"]] == [
        p["raw_sha256"] for p in source["pages"]
    ]
    assert manifest["input"]["market"] == "DE"
    assert manifest["source"]["market"] == "US"
    assert manifest["source"]["book"] == str(book.resolve())
    assert manifest["source"]["copied_at"]
    assert source["source"] is None

    ideas = _json(COPY / "ideas.json")
    assert ideas["book"]["title"] == "Dinos zum Ausmalen"
    assert len(ideas["book"]["keywords"]) == 7
    assert ideas["pages"] == _json(book / "ideas.json")["pages"]
    html = (COPY / "description.html").read_text(encoding="utf-8")
    assert html.startswith("<b>Dinos zum Ausmalen</b>") and "Feinmotorik" in html
    assert manifest["description"]["language"] == "de"
    assert manifest["pricing"]["market"] == "DE"
    assert manifest["front_matter"]["copyright"]["language"] == "de"
    assert (COPY / "interior.pdf").is_file() and (COPY / "canva.md").is_file()
    assert manifest["interior"]["pages"] == source["interior"]["pages"]


def test_copy_costs_one_text_call(book: Path) -> None:
    assert main(DE) == ExitCode.OK
    manifest = _manifest()
    assert manifest["cost_usd"] == manifest["ideas"]["cost_usd"] > 0
    assert manifest["cost_usd"] < _manifest(book)["cost_usd"]
    assert all(p["cost_usd"] is None and p["usage"] is None for p in manifest["pages"])
    assert manifest["cover"]["cost_usd"] == 0


def test_later_steps_have_nothing_to_redo(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Po kopii `images` nie ma czego generować: prompty i sumy grafik są aktualne."""
    assert main(DE) == ExitCode.OK
    capsys.readouterr()
    assert main(["images", str(COPY), "--plan", "--json"]) == ExitCode.OK
    assert json.loads(capsys.readouterr().out)["items"] == []
    before = _files(COPY)
    assert main(["finalize", str(COPY)]) == ExitCode.OK
    after = _files(COPY)
    assert after["interior.pdf"] == before["interior.pdf"]


def test_published_entry_stays_with_the_original(book: Path) -> None:
    assert main(["published", ARG, "--asin", "B0TEST0001"]) == ExitCode.OK
    assert main(DE) == ExitCode.OK
    assert _manifest()["published"] is None
    assert _manifest(book)["published"]["asin"] == "B0TEST0001"


def test_copy_limit_and_output_dir(book: Path, tmp_path: Path) -> None:
    other = tmp_path / "niemieckie"
    assert main([*DE, "--max-cost", "1.5", "--output-dir", str(other)]) == ExitCode.OK
    data = _manifest(other / COPY.name)["input"]
    assert data["max_cost"] == 1.5 and data["output_dir"] == str(other.resolve())
    assert data["config_file"] is None and data["overrides"] == []
    assert not COPY.exists()


# --- Okładka ---------------------------------------------------------------------------------


def test_cover_is_rebuilt_from_saved_images(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(DE) == ExitCode.OK
    out = capsys.readouterr().out
    assert "z zapisanych grafik (bez wywołań API)" in out and "Koloruję" not in out
    source, cover = _manifest(book)["cover"], _manifest()["cover"]
    assert cover["status"] == "ok"
    assert (cover["title"], cover["subtitle"]) == (
        "Dinos zum Ausmalen",
        "Malbuch für Kinder von 3 bis 5 Jahren",
    )
    for key in ("geometry", "front_page", "thumbnails", "selection"):
        assert cover[key] == source[key]
    assert cover["front"]["colorized"] and cover["back"]["painted"]
    assert cover["front"]["model"] == "fake-image"
    assert cover["front"]["prompt"] == source["front"]["prompt"]
    assert cover["back"]["mode"] == source["back"]["mode"] == "outpaint"
    for name in ("front_color_try1.png", "back_try1.png"):
        raw = Path("cover/raw") / name
        assert (COPY / raw).read_bytes() == (book / raw).read_bytes()
    assert (COPY / "cover/cover.pdf").is_file()
    with Image.open(book / "cover/cover.png") as old, Image.open(COPY / "cover/cover.png") as new:
        assert old.size == new.size
        assert old.tobytes() != new.tobytes()  # inny tytuł


def test_copy_draws_the_age_badge_of_its_market(book: Path) -> None:
    """FR-31: plakietka z wiekiem w języku kopii, z tymi samymi opcjami napisów. Zmiana
    samego trybu podtytułu w oryginale też nie woła modelu obrazu."""
    assert main(["cover", ARG, "--subtitle-mode", "badge"]) == ExitCode.OK
    assert main(DE) == ExitCode.OK
    source, cover = _manifest(book)["cover"], _manifest()["cover"]
    assert source["subtitle_mode"] == cover["subtitle_mode"] == "badge"
    assert source["age_badge"]["lines"] == ["AGES", "3-5"]
    assert cover["age_badge"]["lines"] == ["ALTER", "3-5 JAHRE"]
    assert cover["age_badge"]["shape"] == source["age_badge"]["shape"]
    assert cover["text_options"] == source["text_options"]


def test_cover_from_before_fr31_keeps_the_subtitle_in_the_copy(book: Path) -> None:
    path = book / "manifest.json"
    data = _json(path)
    for key in ("text_options", "age_badge", "subtitle_mode", "subtitle_thumb_px"):
        data["cover"].pop(key)
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(DE) == ExitCode.OK
    cover = _manifest()["cover"]
    assert cover["subtitle_mode"] == "text" and cover["age_badge"] is None


def test_chosen_back_try_is_used(book: Path) -> None:
    """Odrzucone próby tyłu zostają w oryginale: kopia bierze tę, którą wybrał program."""
    path = book / "manifest.json"
    data = _json(path)
    raw = book / "cover/raw"
    (raw / "back_try2.png").write_bytes((raw / "back_try1.png").read_bytes())
    (raw / "back_try1.png").write_bytes(b"zepsuta")
    data["cover"]["back"].update(
        attempts=2,
        chosen_attempt=2,
        raw_files=["cover/raw/back_try1.png", "cover/raw/back_try2.png"],
    )
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(DE) == ExitCode.OK
    assert (COPY / "cover/raw/back_try1.png").read_bytes() == (raw / "back_try2.png").read_bytes()


def test_old_cover_keeps_its_title_colors(book: Path) -> None:
    """Okładka sprzed #135 ma tytuł w kolorach z ustawień, więc kopia też."""
    path = book / "manifest.json"
    data = _json(path)
    data["cover"]["title_colors"] = None
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(DE) == ExitCode.OK
    assert _manifest()["cover"]["title_colors"]["source"] == "config"


def test_missing_cover_images_leave_the_cover_out(
    book: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (book / "cover/raw/front_color_try1.png").unlink()
    assert main(DE) == ExitCode.OK
    assert "kopia bez okładki: brak grafik okładki oryginału" in capsys.readouterr().err
    manifest = _manifest()
    assert manifest["cover"] is None and manifest["status"] == "completed"


def test_failed_cover_keeps_the_book(
    book: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (book / "cover/raw/front_color_try1.png").write_bytes(b"to nie PNG")
    assert main(DE) == ExitCode.PARTIAL
    assert f"kdp-studio cover {COPY}" in capsys.readouterr().err
    assert _manifest()["cover"]["status"] == "failed"
    assert _manifest()["status"] == "completed"


def test_rejected_cover_stays_rejected(book: Path) -> None:
    path = book / "manifest.json"
    data = _json(path)
    issue = {"criterion": "text", "detail": "napis"}
    data["cover"].update(status="qa_failed", qa={"pass": False, "issues": [issue]})
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(DE) == ExitCode.OK
    cover = _manifest()["cover"]
    assert cover["status"] == "qa_failed" and cover["qa"]["issues"] == [issue]


# --- A+ --------------------------------------------------------------------------------------


def test_aplus_texts_are_translated(book: Path, text: FakeTextProvider) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    assert main(DE) == ExitCode.OK
    call = _copy_calls(text)[0]
    assert "header_fan.headline: Dinosaurs to Color" in call.user
    assert "alt.features_1: Coloring page with a dinosaur by a volcano" in call.user
    # Zakazane sformułowania po niemiecku.
    assert "Amazon A+ rules" in call.system and "Weihnachtsgeschenk" in call.system
    source, aplus = _manifest(book)["aplus"], _manifest()["aplus"]
    assert aplus["status"] == "ok" and aplus["cost_usd"] == 0
    assert aplus["texts"]["header_fan"]["headline"] == "Dinosaurier ausmalen"
    assert aplus["texts"]["features"]["columns"][0]["headline"] == "Dicke Linien 1"
    assert any(
        "Seiten" in fact or "Malvorlagen" in fact
        for fact in aplus["texts"]["overlay_facts"]["items"]
    )
    assert [m["pages"] for m in aplus["modules"]] == [m["pages"] for m in source["modules"]]
    written = yaml.safe_load((COPY / "aplus/texts.yaml").read_text(encoding="utf-8"))
    assert written["alt"] == aplus["texts"]["alt"]
    assert "Dinosaurier ausmalen" in (COPY / "aplus.html").read_text(encoding="utf-8")


def test_aplus_of_the_copy_is_up_to_date(book: Path, text: FakeTextProvider) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    assert main(DE) == ExitCode.OK
    before = len(text.calls)
    assert main(["aplus", str(COPY)]) == ExitCode.OK
    assert len(text.calls) == before


def test_saved_aplus_images_are_reused_despite_new_settings(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zmiana modelu albo jakości w ustawieniach nie może zgubić zapisanych grafik kolumn."""
    fake = _fake_images(monkeypatch)
    command = ["aplus", ARG, "--feature-images", "--no-qa", "--image-quality", "low"]
    assert main(command) == ExitCode.OK
    assert len(fake.requests) == 3
    _no_image_model(monkeypatch)
    assert main(DE) == ExitCode.OK
    source, aplus = _manifest(book)["aplus"], _manifest()["aplus"]
    assert aplus["feature_images"] == source["feature_images"]
    for k in (1, 2, 3):
        raw = f"aplus/raw/features_{k}.png"
        assert (COPY / raw).read_bytes() == (book / raw).read_bytes()


def test_comparison_chart_is_left_to_fill_in(book: Path) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    path = book / "manifest.json"
    data = _json(path)
    data["aplus"]["modules"].append(
        {"name": "comparison", "editor": "Standard Comparison Chart", "files": [], "pages": []}
    )
    data["aplus"]["chart"] = [
        {"asin": "B0TEST0002", "book": "inna", "title": "Other book", "rows": {}}
    ]
    path.write_text(json.dumps(data), encoding="utf-8")
    assert main(DE) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert aplus["chart"] == []
    assert "do uzupełnienia" in aplus["modules"][-1]["skipped"]
    assert "Other book" not in (COPY / "aplus.html").read_text(encoding="utf-8")


# --- Strony wstępne --------------------------------------------------------------------------


def test_front_pages_keep_their_art(
    monkeypatch: pytest.MonkeyPatch, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["--pages", "12", "--front-matter", "--instructions", "--first-page", "title"]
    assert main([*BASE, *args]) == ExitCode.OK
    _no_image_model(monkeypatch)
    assert main(DE) == ExitCode.OK
    source, copy = _manifest(BOOK_DIR)["front_matter"], _manifest()["front_matter"]
    for kind in ("title", "instructions"):
        assert copy[kind]["status"] == "ok"
        assert copy[kind]["raw_sha256"] == source[kind]["raw_sha256"]
        assert copy[kind]["layout"] == source[kind]["layout"]
        name = f"front_{kind}.png"
        assert (COPY / name).read_bytes() != (BOOK_DIR / name).read_bytes()
    # Nowy tytuł zmienia prompt strony tytułowej, ale jej grafika zostaje: nic do zapłacenia.
    capsys.readouterr()
    assert main(["front-matter", str(COPY), "--plan", "--json"]) == ExitCode.OK
    assert json.loads(capsys.readouterr().out)["cost_usd"] == 0


def test_belongs_to_page_gets_the_market_text(
    monkeypatch: pytest.MonkeyPatch, text: FakeTextProvider
) -> None:
    assert main([*BASE, "--pages", "12", "--belongs-to-page"]) == ExitCode.OK
    _no_image_model(monkeypatch)
    assert main(DE) == ExitCode.OK
    front = _manifest()["front_matter"]["belongs_to"]
    assert front["status"] == "ok"
    name = "front_belongs_to.png"
    assert (COPY / name).read_bytes() != (BOOK_DIR / name).read_bytes()


# --- Odmowy przed wywołaniem modelu --------------------------------------------------------------


def _refused(text: FakeTextProvider, capsys: pytest.CaptureFixture[str], *args: str) -> str:
    calls = len(text.calls)
    capsys.readouterr()
    assert main(["market-copy", ARG, *args]) == ExitCode.VALIDATION_ERROR
    assert len(text.calls) == calls
    return capsys.readouterr().err


@pytest.mark.parametrize("market", ["UK", "CA", "AU", "US"])
def test_same_language_is_refused(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str], market: str
) -> None:
    assert "byłaby duplikatem" in _refused(text, capsys, "--market", market)
    assert not BOOK_DIR.with_name(f"{BOOK_DIR.name}_{market.lower()}").exists()


def test_market_without_glyphs_or_unknown_is_refused(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    assert "nie ma znaków" in _refused(text, capsys, "--market", "JP")
    assert "nieznany rynek 'XX'" in _refused(text, capsys, "--market", "XX")


def test_unfinished_book_is_refused(
    text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["ideas", *BASE[1:], "--pages", "12"]) == ExitCode.OK
    assert "oryginał nie jest gotowy" in _refused(text, capsys, "--market", "DE")


def test_existing_target_is_refused(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    COPY.mkdir()
    assert "już istnieje" in _refused(text, capsys, "--market", "DE")
    assert list(COPY.iterdir()) == []


def test_busy_original_is_refused(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    (book / ".kdp-studio.lock").write_text("pid 1, teraz\n", encoding="utf-8")
    assert "pracuje inne uruchomienie" in _refused(text, capsys, "--market", "DE")


def test_copy_markets_have_another_language(book: Path) -> None:
    manifest = Manifest.model_validate_json((book / "manifest.json").read_bytes())
    markets = copy_markets(load_config(), manifest)
    assert "DE" in markets and "PL" in markets
    assert not {"US", "UK", "CA", "AU", "JP"} & set(markets)


# --- Plan ------------------------------------------------------------------------------------


def test_plan_writes_nothing(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    before, calls = _files(book), len(text.calls)
    assert main([*DE, "--plan", "--json"]) == ExitCode.OK
    plan = json.loads(capsys.readouterr().out)
    assert plan["step"] == "market-copy" and Path(plan["book"]) == COPY
    (item,) = plan["items"]
    (call,) = item["calls"]
    assert (call["kind"], call["count"], call["max_count"]) == ("text", 1, 2)
    assert any("okładka" in note for note in plan["notes"])
    assert _files(book) == before and len(text.calls) == calls
    assert not COPY.exists()


# --- Wywołanie modelu ----------------------------------------------------------------------------


def _answers(*responses: dict[str, Any]) -> Callable[[str, str], dict[str, Any]]:
    queue = list(responses)
    return lambda system, user: queue.pop(0) if len(queue) > 1 else queue[0]


def test_prompt_asks_for_a_new_title_and_a_translation(book: Path, text: FakeTextProvider) -> None:
    assert main(DE) == ExitCode.OK
    call = _copy_calls(text)[0]
    assert "write them from scratch for buyers on amazon.de" in call.system
    assert "Write title, subtitle, description and keywords in German" in call.system
    assert "Original title (only what the book promises, do not translate it): Dino" in call.user
    assert "The 12 coloring pages of the book" in call.user
    assert "12. Dinosaur 12: A friendly dinosaur number 12" in call.user
    assert "benefit 2: Calm, screen-free time" in call.user
    assert "return an empty list of A+ texts" in call.user


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({"title": "LEGO Dinos"}, "LEGO"),
        ({"title": "Dinos 恐竜"}, "恐竜"),
        ({"title": ""}, "niepoprawne metadane"),
    ],
)
def test_bad_texts_retry_once_then_fail(
    book: Path,
    text: FakeTextProvider,
    capsys: pytest.CaptureFixture[str],
    bad: dict[str, Any],
    message: str,
) -> None:
    text.routes["_LLMMarketCopy"] = _answers(market_copy_response(**bad), market_copy_response())
    assert main(DE) == ExitCode.OK
    first, second = _copy_calls(text)
    assert second.user.startswith(first.user) and message in second.user
    assert _json(COPY / "ideas.json")["book"]["title"] == "Dinos zum Ausmalen"

    text.routes["_LLMMarketCopy"] = market_copy_response(**bad)
    capsys.readouterr()
    other = ["--output-dir", "inne"]
    assert main([*DE, *other]) == ExitCode.PROVIDER_ERROR
    assert message in capsys.readouterr().err
    assert not (Path("inne") / COPY.name).exists()  # po błędzie modelu nie ma katalogu


def test_few_keywords_are_a_warning_after_the_retry(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    text.routes["_LLMMarketCopy"] = market_copy_response(
        keywords=market_copy_response()["book"]["keywords"][:5]
    )
    assert main(DE) == ExitCode.OK
    assert len(_copy_calls(text)) == 2
    assert "model zwrócił 5 słów kluczowych zamiast 7" in capsys.readouterr().err
    assert _manifest()["ideas"]["usage"]["input_tokens"] > 0


def test_unsupported_keyword_is_a_warning(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    response = market_copy_response()
    response["book"]["keywords"][0].update(phrase="einhorn malbuch", motifs=["unicorn"])
    text.routes["_LLMMarketCopy"] = response
    assert main(DE) == ExitCode.OK
    err = capsys.readouterr().err
    assert "słowa kluczowe obiecują motyw" in err and "einhorn malbuch" in err


FULL = AplusCopy(
    header_fan=HeaderCopy(headline="Cover", subheadline="", body="Body"),
    overlay_facts=OverlayCopy(headline="Inside", items=["12 pages"]),
    features=FeaturesCopy(headline="Fun", columns=[ColumnCopy(headline="A", body="B")]),
    alt={"logo": "Banner", "chart_1": "Chart", "features_1": "Page"},
)


def test_aplus_fields_skip_what_the_program_writes() -> None:
    assert aplus_fields(FULL) == {
        "header_fan.headline": "Cover",
        "header_fan.body": "Body",
        "overlay_facts.headline": "Inside",
        "features.headline": "Fun",
        "features.1.headline": "A",
        "features.1.body": "B",
        "alt.features_1": "Page",
    }


def test_missing_translation_is_empty_not_english() -> None:
    copy = translated_copy(FULL, {"features.1.headline": "Eins"}, ["12 Seiten"])
    assert copy.header_fan == HeaderCopy()
    assert copy.overlay_facts == OverlayCopy(headline="", items=["12 Seiten"])
    assert copy.features is not None and copy.features.columns[0] == ColumnCopy(headline="Eins")
    assert copy.alt == {}
    assert FULL.features is not None and FULL.features.columns[0].headline == "A"  # bez zmian


def _writer_inputs(config: AppConfig) -> tuple[Any, Any]:
    from kdp_studio.models import BookIdeas, BookSpec

    data = llm_ideas_response(3)
    raw = _LLMBook.model_validate(data["book"])
    ideas = BookIdeas.model_validate(
        {
            "book": {
                "title": raw.title,
                "subtitle": raw.subtitle,
                "description": "Opis starej książki.",
                "keywords": [],
            },
            "pages": [{"id": f"idea_{i:02d}", **p} for i, p in enumerate(data["pages"], 1)],
        }
    )
    spec = BookSpec(
        theme="Dinozaury",
        age="przedszkole",
        style="kawaii",
        format="letter",
        pages=3,
        front_matter_pages=2,
        market="DE",
    )
    return spec, ideas


def test_old_description_without_parts_is_translated(repo_config: AppConfig) -> None:
    spec, ideas = _writer_inputs(repo_config)
    _, user = market_copy_prompts(spec, repo_config, ideas, None)
    assert "about: Opis starej książki." in user


def test_banned_and_missing_aplus_texts(repo_config: AppConfig) -> None:
    """Zakazane sformułowanie i pole bez tłumaczenia: jedno ponowienie, potem ostrzeżenia."""
    spec, ideas = _writer_inputs(repo_config)
    response = market_copy_response()
    response["aplus_texts"] = [
        {"id": "header_fan.headline", "text": "Das perfekte Geschenk"},
        {"id": "nieznane", "text": "pomijane"},
    ]
    provider = FakeTextProvider([response])
    result = MarketCopyWriter(provider, repo_config.for_market("DE")).write(spec, ideas, FULL, [])
    assert result.attempts == len(provider.calls) == 2
    assert any("bez tłumaczenia: header_fan.body" in w for w in result.warnings)
    assert any("Geschenk" in w or "perfekt" in w for w in result.warnings)


def test_usable_answer_survives_a_failed_retry(repo_config: AppConfig) -> None:
    spec, ideas = _writer_inputs(repo_config)

    class Flaky(FakeTextProvider):
        def complete_json(self, system: str, user: str, schema: Any) -> Any:
            if self.calls:
                raise ProviderError("przeciążony", fatal=False)
            return super().complete_json(system, user, schema)

    few = market_copy_response(keywords=market_copy_response()["book"]["keywords"][:3])
    result = MarketCopyWriter(Flaky([few]), repo_config.for_market("DE")).write(
        spec, ideas, None, []
    )
    assert result.book.title == "Dinos zum Ausmalen" and result.aplus is None


def test_saved_images_end_with_a_non_fatal_error(tmp_path: Path) -> None:
    images = SavedImages("fake", "fake-image", "3:4", [tmp_path / "brak.png"])
    assert images.supported_aspects() == ["3:4"]
    for _ in range(2):
        with pytest.raises(ProviderError) as e:
            images.generate(ImageRequest(prompt="", aspect="3:4"))
        assert not e.value.fatal
