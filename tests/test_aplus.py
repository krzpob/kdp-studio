"""FR-24: A+ Content (`kdp-studio aplus`)."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np
import pytest
import yaml
from PIL import Image, ImageDraw

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AplusBannerLimits, AplusSettings, AppConfig, ConfigError, load_config
from kdp_studio.pipeline import aplus_images as ai
from kdp_studio.pipeline.aplus_models import AplusCopy, ColumnCopy, FeaturesCopy, OverlayCopy
from kdp_studio.pipeline.aplus_qa import page_format
from kdp_studio.pipeline.aplus_text import alt_issues, apply_limits, banned_hits, clip, copy_issues
from kdp_studio.pipeline.cmyk import NaiveConverter
from kdp_studio.providers.base import ProviderError
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider, FakeVisionProvider
from kdp_studio.services.aplus import SaveAplusTextsRequest, read_aplus_texts, save_aplus_texts
from kdp_studio.services.common import open_book
from kdp_studio.services.errors import DataError
from tests.conftest import ConfigDirFactory, fake_settings
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_cli import (
    BOOK_DIR,
    fake_text_provider,  # noqa: F401  (autouse: fałszywi dostawcy)
)

ARG = str(BOOK_DIR)
GENERATE = ["generate", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
GOOD: dict[str, Any] = {
    "header": {
        "headline": "Dinosaurs to Color",
        "subheadline": "Big, friendly dinosaurs",
        "body": "Every page shows a cheerful dinosaur.",
    },
    "pages_header": {"headline": "Inside the book", "subheadline": "", "body": ""},
    "overlay_headline": "What's inside",
    "features_headline": "Calm, screen-free fun",
    "columns": [
        {"headline": "Bold lines", "body": "Thick outlines are easy to color."},
        {"headline": "Friendly faces", "body": "Smiling dinosaurs spark stories."},
        {"headline": "Simple shapes", "body": "Large areas suit small hands."},
    ],
    "alt_texts": [
        {"image": "header_fan", "text": "Front and back covers of a dinosaur coloring book"},
        {"image": "overlay_facts", "text": "A row of three dinosaur coloring pages"},
        {"image": "features_1", "text": "Coloring page with a dinosaur by a volcano"},
        {"image": "features_2", "text": "Coloring page with two dinosaurs playing"},
        {"image": "features_3", "text": "Coloring page with a baby dinosaur hatching"},
        {"image": "header_pages", "text": "Three inside pages fanned out"},
    ],
}
BAD = {
    **GOOD,
    "columns": [*GOOD["columns"][:2], {"headline": "Perfect gift", "body": "Order now!"}],
}


@pytest.fixture
def text(fake_text_provider: FakeTextProvider) -> FakeTextProvider:  # noqa: F811
    """Fałszywy model tekstu z autouse fixture; teksty A+ z `GOOD`."""
    fake_text_provider.routes["_AplusTexts"] = GOOD
    return fake_text_provider


@pytest.fixture
def book(monkeypatch: pytest.MonkeyPatch, text: FakeTextProvider) -> Path:
    """Gotowa książka z okładką bez koloru (bez API)."""
    monkeypatch.setattr(cli, "cmyk_converter", lambda settings: NaiveConverter())
    assert main([*GENERATE, "--pages", "10"]) == ExitCode.OK
    assert main(["cover", ARG, "--no-color", "--no-select-pages"]) == ExitCode.OK
    return BOOK_DIR


def _manifest() -> dict[str, Any]:
    data = json.loads((BOOK_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _aplus_calls(provider: FakeTextProvider) -> int:
    return sum(1 for c in provider.calls if c.schema.__name__ == "_AplusTexts")


# --- Polecenie -----------------------------------------------------------------------------


def test_aplus_needs_the_cover(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([*GENERATE, "--pages", "10"]) == ExitCode.OK
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.VALIDATION_ERROR
    assert "brak gotowej okładki (FR-15)" in capsys.readouterr().err
    assert not (BOOK_DIR / "aplus").exists()


def test_aplus_writes_images_texts_and_preview(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    before = _manifest()["cost_usd"]
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.OK
    captured = capsys.readouterr()
    assert "w jej miejscu drugi mockup" in captured.err  # bez książek do tabeli porównawczej
    assert "logo: pominięty (brak banera" in captured.out
    names = sorted(p.name for p in (book / "aplus").iterdir())
    assert names == [
        "02_header_fan.jpg",
        "03_overlay_facts.jpg",
        "04_features_1.jpg",
        "04_features_2.jpg",
        "04_features_3.jpg",
        "05_header_pages.jpg",
        "texts.yaml",
    ]
    sizes = {
        "02_header_fan.jpg": (1940, 1200),
        "03_overlay_facts.jpg": (1940, 600),
        "04_features_1.jpg": (600, 600),
        "05_header_pages.jpg": (1940, 1200),
    }
    for name, size in sizes.items():
        path = book / "aplus" / name
        with Image.open(path) as image:
            assert (image.size, image.mode, image.format) == (size, "RGB", "JPEG")
        assert path.stat().st_size < 2 * 1024 * 1024
    data = _manifest()
    aplus = data["aplus"]
    assert [m["name"] for m in aplus["modules"]] == [
        "logo",
        "header_fan",
        "overlay_facts",
        "features",
        "header_pages",
    ]
    assert aplus["modules"][0]["skipped"].startswith("brak banera")
    assert (
        aplus["background"]["name"] in load_config().settings.aplus.header_fan.background.candidates
    )
    assert aplus["texts"]["features"]["columns"][0]["headline"] == "Bold lines"
    items = aplus["texts"]["overlay_facts"]["items"]
    assert items[0].startswith("10 single-sided coloring pages")  # fakty z manifestu, nie z modelu
    assert aplus["cost_usd"] > 0 and data["cost_usd"] == pytest.approx(before + aplus["cost_usd"])
    assert _aplus_calls(text) == 1
    texts = yaml.safe_load((book / "aplus" / "texts.yaml").read_text(encoding="utf-8"))
    assert texts["header_fan"]["headline"] == "Dinosaurs to Color"
    page = (book / "aplus.html").read_text(encoding="utf-8")
    assert page.count('data-copy="') >= 10 and "aplus/02_header_fan.jpg" in page
    assert "lista numerowaną" not in page and "listę numerowaną" in page


def test_rerun_reuses_images_and_texts(
    book: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    first = _manifest()["aplus"]
    capsys.readouterr()

    def no_text_provider(name: str, model: str) -> FakeTextProvider:
        raise AssertionError("bez zmian teksty nie wymagają modelu")

    monkeypatch.setattr(cli, "create_text_provider", no_text_provider)
    assert main(["aplus", ARG]) == ExitCode.OK
    out = capsys.readouterr().out
    assert "(aktualne, bez zmian)" in out and "Teksty A+: zapisane" in out
    second = _manifest()["aplus"]
    assert second["images_sha256"] == first["images_sha256"]
    assert second["cost_usd"] == first["cost_usd"]


def test_hand_edited_texts_are_kept(book: Path, text: FakeTextProvider) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    path = book / "aplus" / "texts.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    data["header_fan"]["headline"] = "My own headline"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    assert main(["aplus", ARG]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert aplus["texts_edited"] is True
    assert aplus["texts"]["header_fan"]["headline"] == "My own headline"
    assert _aplus_calls(text) == 1
    assert "My own headline" in (book / "aplus.html").read_text(encoding="utf-8")


def test_broken_texts_file_is_exit_1(book: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    (book / "aplus" / "texts.yaml").write_text("header_fan: {headlien: x}\n", encoding="utf-8")
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.VALIDATION_ERROR
    assert "zły format tekstów A+" in capsys.readouterr().err


def test_banned_phrases_retry_once(book: Path, text: FakeTextProvider) -> None:
    answers = iter([BAD, GOOD])
    text.routes["_AplusTexts"] = lambda system, user: next(answers)
    assert main(["aplus", ARG]) == ExitCode.OK
    calls = [c for c in text.calls if c.schema.__name__ == "_AplusTexts"]
    assert len(calls) == 2
    assert "broke the A+ rules" in calls[1].user and "„perfect”" in calls[1].user
    assert not any(w.startswith("teksty A+") for w in _manifest()["aplus"]["warnings"])


def test_banned_phrases_twice_are_warnings(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    text.routes["_AplusTexts"] = BAD
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.OK
    err = capsys.readouterr().err
    assert "teksty A+: przechwałka: „perfect”" in err
    assert "teksty A+: nacisk czasem: „now”" in err
    assert _aplus_calls(text) == 2


def test_alt_text_for_every_image(book: Path, text: FakeTextProvider) -> None:
    assert main(["aplus", ARG]) == ExitCode.OK
    call = next(c for c in text.calls if c.schema.__name__ == "_AplusTexts")
    assert "Image header_fan: The front and back covers" in call.user
    assert "Image features_1: A black-and-white coloring page from the book:" in call.user
    assert "screen readers" in call.system and "alt text 99" in call.system
    texts = yaml.safe_load((book / "aplus" / "texts.yaml").read_text(encoding="utf-8"))
    keys = ["header_fan", "overlay_facts", "features_1", "features_2", "features_3"]
    assert sorted(texts["alt"]) == sorted([*keys, "header_pages"])
    aplus = _manifest()["aplus"]
    assert aplus["texts"]["alt"]["features_1"] == "Coloring page with a dinosaur by a volcano"
    assert not any("tekstu alternatywnego" in w for w in aplus["warnings"])
    page = (book / "aplus.html").read_text(encoding="utf-8")
    assert 'alt="Coloring page with a dinosaur by a volcano"' in page
    assert page.count("Tekst alternatywny") >= 6


def test_missing_alt_text_is_a_warning(
    book: Path, text: FakeTextProvider, capsys: pytest.CaptureFixture[str]
) -> None:
    alts = [a for a in GOOD["alt_texts"] if a["image"] != "features_2"]
    alts.append({"image": "made_up", "text": "Something else"})
    text.routes["_AplusTexts"] = {**GOOD, "alt_texts": alts}
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.OK
    assert "brak tekstu alternatywnego: features_2" in capsys.readouterr().err
    texts = _manifest()["aplus"]["texts"]["alt"]
    assert "made_up" not in texts and "features_2" not in texts
    assert "Brak tekstu alternatywnego" in (book / "aplus.html").read_text(encoding="utf-8")


def test_logo_alt_text_comes_from_settings(
    book: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logo = tmp_path / "logo.png"
    Image.new("RGB", (600, 180), (30, 60, 90)).save(logo)
    settings_path = Path(os.environ["KDP_STUDIO_CONFIG_DIR"]) / "settings.yaml"
    settings = yaml.safe_load(settings_path.read_text(encoding="utf-8"))
    settings["aplus"]["logo"] = str(logo)
    settings_path.write_text(yaml.safe_dump(settings, allow_unicode=True), encoding="utf-8")
    capsys.readouterr()
    assert main(["aplus", ARG]) == ExitCode.OK
    assert "brak tekstu alternatywnego: logo (baner: ustaw aplus.logo_alt)" in (
        capsys.readouterr().err
    )
    settings["aplus"]["logo_alt"] = "Mira Blue coloring books logo"
    settings_path.write_text(yaml.safe_dump(settings, allow_unicode=True), encoding="utf-8")
    assert main(["aplus", ARG]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert aplus["texts"]["alt"]["logo"] == "Mira Blue coloring books logo"
    assert not any("tekstu alternatywnego" in w for w in aplus["warnings"])
    assert 'alt="Mira Blue coloring books logo"' in (book / "aplus.html").read_text(
        encoding="utf-8"
    )


def test_comparison_chart_from_other_manifests(
    book: Path, text: FakeTextProvider, tmp_path: Path
) -> None:
    other = ["generate", "--theme", "Kotki", "--age", "przedszkole", "--style", "kawaii"]
    assert main([*other, "--pages", "12"]) == ExitCode.OK
    path = tmp_path / "k.yaml"
    entries = [{"asin": "B0TEST0001", "book": "output/kotki_przedszkole_kawaii_letter"}]
    path.write_text(yaml.safe_dump({"aplus": {"comparison": entries}}), encoding="utf-8")
    assert main(["aplus", ARG, "--config-file", str(path)]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert [m["name"] for m in aplus["modules"]][-1] == "comparison"
    chart = aplus["chart"]
    assert [c["asin"] for c in chart] == [None, "B0TEST0001"]
    assert chart[1]["rows"]["Coloring pages"] == "12"
    assert "Age" in chart[0]["rows"] and "8.5 × 11 in" in chart[0]["rows"]["Page size"]
    assert "B0TEST0001" in (book / "aplus.html").read_text(encoding="utf-8")


def test_comparison_takes_asin_from_published_books(
    book: Path, text: FakeTextProvider, tmp_path: Path
) -> None:
    """FR-28: katalog opublikowanej książki wystarczy, ASIN jest w jej manifeście."""
    kotki, misie = (
        "output/kotki_przedszkole_kawaii_letter",
        "output/misie_przedszkole_kawaii_letter",
    )
    for theme in ("Kotki", "Misie"):
        other = ["generate", "--theme", theme, "--age", "przedszkole", "--style", "kawaii"]
        assert main([*other, "--pages", "12"]) == ExitCode.OK
    assert main(["published", kotki, "--asin", "B0KOTKI001"]) == ExitCode.OK
    assert main(["published", ARG, "--asin", "B0DINO0001"]) == ExitCode.OK
    path = tmp_path / "k.yaml"
    entries = [{"book": kotki}, {"book": misie}]  # misie bez publikacji i bez ASIN
    path.write_text(yaml.safe_dump({"aplus": {"comparison": entries}}), encoding="utf-8")
    assert main(["aplus", ARG, "--config-file", str(path)]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert [c["asin"] for c in aplus["chart"]] == ["B0DINO0001", "B0KOTKI001"]
    assert any("misie" in w and "brak ASIN" in w for w in aplus["warnings"])


def test_color_page_uses_the_image_model_once(book: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeImageProvider(size=(64, 80))
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: fake)
    assert main(["aplus", ARG, "--color-page"]) == ExitCode.OK
    assert len(fake.requests) == 1 and fake.requests[0].reference_image is not None
    color = _manifest()["aplus"]["color_page"]
    assert (book / color["raw"]).is_file()
    assert main(["aplus", ARG, "--color-page"]) == ExitCode.OK
    assert len(fake.requests) == 1  # ta sama strona: bez nowego kolorowania


# --- Teksty ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("Christmas coloring book with Santa, reindeer and gingerbread houses", None),
        ("Calm, screen-free fun for kids", None),
        ("Get it in time for Christmas", "święto"),
        ("The perfect Christmas gift for kids", "przechwałka"),
        ("A Christmas present for little artists", "święto"),
        ("Stocking stuffer with dinosaurs", "święto"),
        ("Fun for the holidays", "święto"),
        ("Our best book yet", "przechwałka"),
        ("Available now", "nacisk czasem"),
        ("Bonus pages inside", "sprzedaż"),
    ],
)
def test_banned_phrases(repo_config: AppConfig, text: str, hit: str | None) -> None:
    banned = repo_config.markets.aplus_texts["en"].banned
    hits = banned_hits([text], banned)
    if hit is None:
        assert hits == []
    else:
        assert any(h.startswith(hit) for h in hits), hits


def test_polish_holiday_as_occasion(repo_config: AppConfig) -> None:
    banned = repo_config.markets.aplus_texts["pl"].banned
    assert banned_hits(["Kolorowanka na święta dla dzieci"], banned)
    assert banned_hits(["Kolorowanka z Mikołajem i reniferami"], banned) == []


@pytest.mark.parametrize(
    ("lang", "text", "hit"),
    [
        ("it", "Libro da colorare con Babbo Natale e le renne", None),
        ("it", "Idea regalo per Natale", "święto"),
        ("it", "Ordina prima della Befana", "święto"),
        ("it", "Solo fino a Natale", "święto"),
        ("it", "Ordina in tempo per la Befana", "święto"),
        ("it", "Disegni con la Befana e le calze", None),
        ("it", "Il migliore libro da colorare", "przechwałka"),
        ("it", "Un libro migliore per la sera", None),
        ("it", "Spedizione gratuita", "sprzedaż"),
        ("es", "Libro para colorear con los Reyes Magos y sus camellos", None),
        ("es", "Regalo de Reyes para niños", "święto"),
        ("es", "Pide antes de Navidad", "święto"),
        ("es", "Solo hasta Navidad", "święto"),
        ("es", "Pídelo a tiempo para Reyes", "święto"),
        ("es", "El mejor libro para colorear", "przechwałka"),
        ("es", "Envío gratis", "sprzedaż"),
    ],
)
def test_italian_and_spanish_banned_phrases(
    repo_config: AppConfig, lang: str, text: str, hit: str | None
) -> None:
    hits = banned_hits([text], repo_config.markets.aplus_texts[lang].banned)  # #142
    if hit is None:
        assert hits == []
    else:
        assert any(h.startswith(hit) for h in hits), hits


@pytest.mark.parametrize(
    ("lang", "text", "banned"),
    [
        ("en", "The best gift for Christmas", True),
        ("en", "Best buy for summer vacation", True),
        ("en", "The ideal birthday present", True),
        ("en", "A gift idea for young artists", False),
        ("pl", "Najlepszy prezent na święta", True),
        ("pl", "Najlepszy zakup na wakacje", True),
        ("pl", "Idealny prezent na urodziny", True),
        ("pl", "Sprawdzi się jako prezent", False),
        ("pl", "Dobry pomysł na prezent dla małej artystki", False),
        ("de", "Das beste Geschenk zu Weihnachten", True),
        ("de", "Ideales Geschenk zum Geburtstag", True),
        ("de", "Ein schönes Geschenk für kleine Künstler", False),
        ("it", "Il miglior regalo per Natale", True),
        ("it", "Il regalo ideale per il compleanno", True),
        ("it", "Può essere un bel regalo", False),
        ("es", "El mejor regalo para Navidad", True),
        ("es", "Su mejor regalo de cumpleaños", True),
        ("es", "El regalo ideal de cumpleaños", True),
        ("es", "Puede ser un bonito regalo", False),
    ],
)
def test_gift_only_without_superlative(
    repo_config: AppConfig, lang: str, text: str, banned: bool
) -> None:
    """„Najlepszy prezent na …” jest zakazany przy każdej okazji; sam prezent przechodzi."""
    hits = banned_hits([text], repo_config.markets.aplus_texts[lang].banned)
    assert bool(hits) is banned, hits


def test_limits_clip_and_drop_facts(repo_config: AppConfig) -> None:
    limits = repo_config.settings.aplus.limits
    copy = AplusCopy(
        overlay_facts=OverlayCopy(headline="x" * 80, items=["a" * 200, "b" * 90, "c" * 50]),
        features=FeaturesCopy(columns=[ColumnCopy(headline="h", body="word " * 300)]),
    )
    fitted, warnings = apply_limits(copy, limits, AplusBannerLimits())
    assert fitted.overlay_facts is not None and fitted.features is not None
    assert len(fitted.overlay_facts.headline) <= 60
    assert fitted.overlay_facts.items == ["a" * 200, "b" * 90]
    assert len(fitted.features.columns[0].body) <= 1000
    assert any("pominięto" in w for w in warnings) and any("przycięto" in w for w in warnings)


def test_alt_texts_are_clipped_checked_and_unique(repo_config: AppConfig) -> None:
    copy = AplusCopy(alt={"header_fan": "word " * 40, "features_1": "Best coloring book ever"})
    fitted, warnings = apply_limits(copy, repo_config.settings.aplus.limits, AplusBannerLimits())
    assert len(fitted.alt["header_fan"]) <= 99
    assert any(w.startswith("alt.header_fan:") for w in warnings)
    banned = repo_config.markets.aplus_for("en-US")
    assert banned is not None
    assert any("„best”" in i for i in copy_issues(copy, banned.banned))
    same = AplusCopy(alt={"features_1": "A cat", "features_2": "a cat"})
    assert alt_issues(same, ["features_1", "features_2", "features_3"]) == [
        "brak tekstu alternatywnego: features_3",
        "ten sam tekst alternatywny: features_1 i features_2",
    ]


def test_clip_cuts_at_a_word() -> None:
    assert clip("one two three four", 9) == "one two"
    assert clip("short", 10) == "short"


# --- Grafiki ---------------------------------------------------------------------------------


def _solid(rgb: tuple[int, int, int], size: tuple[int, int] = (300, 300)) -> Image.Image:
    return Image.new("RGB", size, rgb)


def test_background_avoids_the_cover_colors(repo_config: AppConfig) -> None:
    settings = repo_config.settings.aplus.header_fan.background
    rose = settings.candidates["pudrowy róż"]
    choice = ai.pick_background([_solid(rose), _solid(rose)], settings)
    assert choice.name != "pudrowy róż" and choice.darkened_steps == 0
    assert choice.scores["pudrowy róż"] < 1


def test_background_is_darkened_below_threshold(repo_config: AppConfig) -> None:
    settings = repo_config.settings.aplus.header_fan.background.model_copy(
        update={"min_delta_e": 30}
    )
    covers = [_solid(rgb) for rgb in settings.candidates.values()]
    choice = ai.pick_background(covers, settings)
    assert choice.darkened_steps > 0 and choice.delta_e >= 30
    base = settings.candidates[choice.name]
    assert all(c < b for c, b in zip(choice.rgb, base, strict=True))


def test_back_book_has_a_shaded_spine_edge() -> None:
    face = _solid((255, 255, 255), (200, 200))
    spine = _solid((200, 40, 40), (10, 200))
    book = ai.flat_book(face, 200, 0, 0.05, spine, 0.85)
    edge = np.asarray(book)[50:150, 202:208, :3]
    assert np.allclose(edge.mean(axis=(0, 1)), (170, 34, 34), atol=3)
    front = ai.flat_book(face, 200, 0, 0.05)
    page_edge = {tuple(px) for px in np.asarray(front)[100, 201:209, :3].tolist()}
    assert page_edge <= {ai.PAGE_BLOCK_RGB, ai.PAGE_LINE_RGB}  # przód: kartki, nie grzbiet


def test_shadow_is_not_cut_at_the_edge() -> None:
    item = Image.new("RGBA", (100, 100), (255, 255, 255, 255))
    shadow, pad = ai.drop_shadow(item, 10, 0.5)
    alpha = np.asarray(shadow.getchannel("A"))
    assert pad == 30 and alpha.shape == (160, 160)
    assert alpha[0].max() == 0 and alpha[-1].max() == 0 and alpha[:, 0].max() == 0


@pytest.mark.parametrize("side", ["right", "left"])
def test_overlay_strip_leaves_the_text_box_empty(repo_config: AppConfig, side: str) -> None:
    """Na komputerze Amazon kładzie ramkę z tekstem nakładki na obrazie (domyślnie po prawej),
    więc strony trafiają na drugą stronę, a pod ramką jest samo tło."""
    overlay = repo_config.settings.aplus.overlay_facts.model_copy(update={"text_side": side})
    page = Image.new("RGB", (300, 300), "white")
    ImageDraw.Draw(page).rectangle((40, 40, 260, 260), outline="black", width=12)
    strip = ai.overlay_strip(
        [page] * 3, (200, 212, 190), repo_config.settings.aplus.header_fan, (1940, 600), overlay
    )
    gray = np.asarray(strip.convert("L"), dtype=np.int16)
    box = int(1940 * overlay.text_width)
    under_box = gray[:, -box:] if side == "right" else gray[:, :box]
    pages = gray[:, :-box] if side == "right" else gray[:, box:]
    assert under_box.min() > 150  # tylko jasne tło, bez konturów stron
    assert pages.min() < 60  # kontury stron po drugiej stronie
    left, _, right, _ = ai.overlay_region((1940, 600), overlay)
    assert right - left > 1940 * 0.6


def test_fan_header_fills_the_frame(repo_config: AppConfig) -> None:
    fan = repo_config.settings.aplus.header_fan
    front, back = _solid((20, 120, 200)), _solid((40, 160, 60))
    image = ai.fan_header(
        front, back, _solid((40, 160, 60), (8, 300)), (232, 206, 200), fan, (970, 600)
    )
    assert image.size == (970, 600) and image.mode == "RGB"
    pixels = np.asarray(image)
    assert tuple(pixels[5, 960]) != (20, 120, 200)  # prawy górny róg: tło, bez okładki
    assert (np.abs(pixels.astype(int) - (20, 120, 200)).sum(axis=2) < 30).mean() > 0.2


def test_save_image_lowers_jpeg_quality_and_rejects_huge_png(tmp_path: Path) -> None:
    rng = np.random.default_rng(1)
    noise = Image.fromarray(rng.integers(0, 255, (1200, 1940, 3), dtype=np.uint8), "RGB")
    settings = AplusSettings(max_file_mb=1.0)
    saved = ai.save_image(noise, tmp_path / "a.jpg", settings)
    assert saved.bytes < 1024 * 1024
    with pytest.raises(ai.AplusImageError, match="poniżej"):
        ai.save_image(
            noise, tmp_path / "a.png", settings.model_copy(update={"image_format": "png"})
        )


def test_logo_is_converted_and_checked(tmp_path: Path) -> None:
    source = tmp_path / "logo.png"
    Image.new("RGBA", (600, 300), (10, 20, 30, 255)).save(source)
    saved, warnings = ai.prepare_logo(source, tmp_path / "01_logo.jpg", AplusSettings())
    with Image.open(saved.path) as image:
        assert image.mode == "RGB"
    assert any("proporcji" in w for w in warnings)


# --- Konfiguracja ----------------------------------------------------------------------------


SIX_MODULES = ("logo", "header_fan", "overlay_facts", "features", "comparison", "header_pages")


@pytest.mark.parametrize(
    ("aplus", "message"),
    [
        (
            {
                "modules": [
                    "logo",
                    "header_fan",
                    "overlay_facts",
                    "features",
                    "comparison",
                    "header_pages",
                ]
            },
            "najwyżej 5",
        ),
        ({"modules": ["logo", "logo"]}, "powtórzony"),
        ({"modules": ["banner"]}, "modules"),
        (
            {"comparison": {"books": [{"asin": f"B0TEST000{i}", "book": "x"} for i in range(7)]}},
            "comparison",
        ),
        ({"comparison": {"books": [{"asin": "bad", "book": "x"}]}}, "asin"),
    ],
)
def test_aplus_config_validation(
    config_dir: ConfigDirFactory, aplus: dict[str, Any], message: str
) -> None:
    directory = config_dir(settings=fake_settings(aplus=aplus))
    with pytest.raises(ConfigError, match=message):
        load_config(directory)


# --- Kolumny z grafikami z modelu ----------------------------------------------------------


def _fake_images(monkeypatch: pytest.MonkeyPatch, **kwargs: Any) -> FakeImageProvider:
    fake = FakeImageProvider(size=(96, 64), **kwargs)
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: fake)
    return fake


def _set_themes(themes: list[dict[str, Any]]) -> None:
    path = Path(os.environ["KDP_STUDIO_CONFIG_DIR"]) / "ages.yaml"
    ages = yaml.safe_load(path.read_text(encoding="utf-8"))
    ages["przedszkole"]["aplus_features"] = themes
    path.write_text(yaml.safe_dump(ages, allow_unicode=True), encoding="utf-8")


MARKERS = {
    "key": "markers",
    "label": "Pisaki",
    "scene": "the coloring page from the book coloured with markers next to a clean back",
    "benefit": "single-sided pages, so markers never spoil the next picture",
    "requires": "single_sided",
    "fact": "single_sided",
}


def test_feature_images_from_age_themes(
    book: Path, text: FakeTextProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    themes = load_config().ages["przedszkole"].aplus_features[:3]
    assert len(fake.requests) == 3
    for request, theme in zip(fake.requests, themes, strict=True):
        assert request.aspect == "1:1" and request.reference_image is not None
        assert theme.scene in request.prompt
        assert "no faces" in request.prompt and "no spiral binding" in request.prompt
        assert "No text" in request.prompt
        fmt = page_format(tuple(_manifest()["layout"]["trim_in"]))
        assert f"The book's format: {fmt}." in request.prompt
    aplus = _manifest()["aplus"]
    assert [f["theme"] for f in aplus["feature_images"]] == [t.key for t in themes]
    for k in (1, 2, 3):
        assert (book / f"aplus/raw/features_{k}.png").is_file()
        with Image.open(book / f"aplus/04_features_{k}.jpg") as image:
            assert image.size == (600, 600)
    call = next(c for c in text.calls if c.schema.__name__ == "_AplusTexts")
    assert f"Write about this benefit: {themes[0].benefit}" in call.user
    assert f"Image features_1: A photo of {themes[0].scene}" in call.user
    assert "AI-generated people" in (book / "aplus.html").read_text(encoding="utf-8")
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    assert len(fake.requests) == 3  # zapamiętane: bez nowych wywołań


def test_feature_column_takes_over_the_single_sided_fact(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_themes([MARKERS])
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    assert len(fake.requests) == 1
    aplus = _manifest()["aplus"]
    assert aplus["texts"]["overlay_facts"]["items"][0] == "10 coloring pages"
    assert any("za mało motywów" in w for w in aplus["warnings"])
    assert aplus["modules"][3]["pages"]  # kolumny 2–3: strony książki


def test_double_sided_book_skips_single_sided_themes(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = {k: v for k, v in MARKERS.items() if k not in ("requires", "fact")}
    _set_themes([MARKERS, {**other, "key": "calm", "label": "Spokój"}])
    data = _manifest()
    data["input"]["single_sided"] = False
    (book / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    assert [f["theme"] for f in _manifest()["aplus"]["feature_images"]] == ["calm"]
    assert len(fake.requests) == 1


def test_failed_feature_image_falls_back_to_the_page(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_images(
        monkeypatch,
        fail=lambda req: (
            ProviderError("moderation_blocked", fatal=False)
            if "chunky wax crayon" in req.prompt
            else None
        ),
    )
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert [f["column"] for f in aplus["feature_images"]] == [2, 3]
    assert any("kolumna 1" in w and "strona książki" in w for w in aplus["warnings"])
    assert len(fake.requests) == 3


def test_color_page_skipped_when_every_column_is_generated(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--feature-images", "--no-qa", "--color-page"]) == ExitCode.OK
    aplus = _manifest()["aplus"]
    assert aplus["color_page"] is None and len(fake.requests) == 3
    assert any("pokolorowana strona" in w for w in aplus["warnings"])


def test_feature_themes_need_unique_keys(repo_config: AppConfig) -> None:
    from kdp_studio.config import AgeProfile

    data = repo_config.ages["przedszkole"].model_dump()
    data["aplus_features"] = [MARKERS, MARKERS]
    with pytest.raises(ValueError, match="klucz motywu powtórzony"):
        AgeProfile.model_validate(data)


# --- Kontrola grafik kolumn (aplus --qa) ---------------------------------------------------


def _feature_vision(
    monkeypatch: pytest.MonkeyPatch, reject: Callable[[str, int], bool]
) -> FakeVisionProvider:
    """Model z wizją dla grafik kolumn; `reject(instrukcje, numer wywołania)` odrzuca."""
    count = {"n": 0}

    def respond(image_png: bytes, instructions: str) -> dict[str, Any]:
        count["n"] += 1
        if reject(instructions, count["n"]):
            issue = {"criterion": "theme_mismatch", "detail": "na odwrocie choinka i gwiazdki"}
            return {"passed": False, "issues": [issue]}
        return {"passed": True, "issues": []}

    vision = FakeVisionProvider(respond)
    monkeypatch.setattr(cli, "create_vision_provider", lambda name, model: vision)
    return vision


CHECKED = {**MARKERS, "checks": ["the turned-over sheet shows a completely blank back"]}


def test_feature_qa_retries_a_rejected_image(book: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_themes([CHECKED])
    fake = _fake_images(monkeypatch)
    vision = _feature_vision(monkeypatch, lambda text, n: n == 1)
    assert main(["aplus", ARG, "--feature-images", "--qa"]) == ExitCode.OK
    assert len(fake.requests) == 2 and len(vision.calls) == 2
    assert "LEFT: the real black-and-white page" in vision.calls[0]
    assert "- the turned-over sheet shows a completely blank back" in vision.calls[0]
    assert (
        "- format: the pages of the book in the photo clearly have other proportions"
        in vision.calls[0]
    )
    entry = _manifest()["aplus"]["feature_images"][0]
    assert entry["attempts"] == 2 and entry["qa"] == {"pass": True, "issues": []}
    assert (book / "aplus/rejected/features_1_try1.png").is_file()
    assert main(["aplus", ARG, "--feature-images", "--qa"]) == ExitCode.OK
    assert len(fake.requests) == 2 and len(vision.calls) == 2  # zapamiętane i sprawdzone


def test_feature_qa_falls_back_to_the_page(book: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_themes([CHECKED])
    fake = _fake_images(monkeypatch)
    _feature_vision(monkeypatch, lambda text, n: True)
    assert main(["aplus", ARG, "--feature-images", "--qa"]) == ExitCode.OK
    assert len(fake.requests) == 3  # pierwsza próba i 2 ponowienia (qa_max_retries)
    aplus = _manifest()["aplus"]
    assert aplus["feature_images"] == []
    assert any(
        "kontrola odrzuciła wszystkie próby: 3" in w and "choinka" in w for w in aplus["warnings"]
    )
    assert len(list((book / "aplus/rejected").glob("features_1_try*.png"))) == 3


def test_feature_qa_checks_images_made_without_it(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_themes([CHECKED])
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--feature-images", "--no-qa"]) == ExitCode.OK
    assert _manifest()["aplus"]["feature_images"][0]["qa"] is None
    vision = _feature_vision(monkeypatch, lambda text, n: n == 1)
    assert main(["aplus", ARG, "--feature-images", "--qa"]) == ExitCode.OK
    assert len(vision.calls) == 2  # zapisana grafika odrzucona, nowa przyjęta
    assert len(fake.requests) == 2
    assert _manifest()["aplus"]["feature_images"][0]["qa"]["pass"] is True


# --- Nowe grafiki wybranych kolumn (aplus --redo-feature) -----------------------------------


def _raws(book: Path) -> dict[int, bytes]:
    return {k: (book / f"aplus/raw/features_{k}.png").read_bytes() for k in (1, 2, 3)}


def _old_images(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    """Pierwsze `aplus`: grafiki o innym rozmiarze niż nowe, żeby było je widać w plikach."""
    old = FakeImageProvider(size=(64, 64))
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: old)
    assert main(["aplus", ARG, "--feature-images", *args]) == ExitCode.OK


def test_redo_feature_changes_only_the_chosen_column(
    book: Path,
    text: FakeTextProvider,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Pierwsze grafiki: wysoka jakość, bez kontroli. Ponowienie ma domyślną jakość i kontrolę.
    _old_images(monkeypatch, "--no-qa", "--image-quality", "high")
    before, old = _manifest()["aplus"], _raws(book)
    fake = _fake_images(monkeypatch)
    vision = _feature_vision(monkeypatch, lambda text, n: False)
    texts = _aplus_calls(text)
    capsys.readouterr()
    # Książka ma już grafiki z modelu, więc --feature-images nie jest potrzebne.
    assert main(["aplus", ARG, "--redo-feature", "2"]) == ExitCode.OK
    assert len(fake.requests) == 1 and len(vision.calls) == 1
    assert _aplus_calls(text) == texts  # teksty zostają
    after, new = _manifest()["aplus"], _raws(book)
    assert new[2] != old[2] and (new[1], new[3]) == (old[1], old[3])
    assert (book / "aplus/rejected/features_2_try1.png").read_bytes() == old[2]
    entries = after["feature_images"]
    assert [e["column"] for e in entries] == [1, 2, 3]
    assert (entries[0], entries[2]) == (before["feature_images"][0], before["feature_images"][2])
    assert entries[1]["qa"] == {"pass": True, "issues": []}
    assert after["images_sha256"] != before["images_sha256"]  # moduły z nową grafiką
    out = capsys.readouterr()
    assert "Poprzednia grafika:" in out.out and "features_2_try1.png" in out.out
    assert "nowe grafiki dostaną też" not in out.err


def test_redo_feature_keeps_earlier_rejected_files(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_images(monkeypatch, "--no-qa")
    for _ in range(2):
        _fake_images(monkeypatch)
        assert main(["aplus", ARG, "--redo-feature", "1,3,1", "--no-qa"]) == ExitCode.OK
    rejected = book / "aplus/rejected"
    names = [f"features_{k}_try{n}.png" for k in (1, 3) for n in (1, 2)]
    assert sorted(p.name for p in rejected.iterdir()) == names
    # Po usunięciu pierwszej próby numer drugiej jest zajęty: nic jej nie nadpisze.
    (rejected / "features_1_try1.png").unlink()
    kept = (rejected / "features_1_try2.png").read_bytes()
    assert main(["aplus", ARG, "--redo-feature", "1", "--no-qa"]) == ExitCode.OK
    assert (rejected / "features_1_try2.png").read_bytes() == kept
    assert (rejected / "features_1_try3.png").is_file()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["2,4,0"], "--redo-feature: bez grafiki z modelu: 0, 4 (kolumny z modelu: 1, 2, 3)"),
        (["2,b,²"], "--redo-feature: to nie są numery kolumn: b, ²"),
        ([","], "--redo-feature: podaj numery kolumn, np. 2 albo 2,3"),
        (["2", "--no-feature-images"], "grafiki z modelu włącza --feature-images"),
    ],
)
def test_redo_feature_errors_change_nothing(
    book: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str,
) -> None:
    _old_images(monkeypatch, "--no-qa")
    before, old = _manifest(), _raws(book)
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--redo-feature", *args]) == ExitCode.VALIDATION_ERROR
    assert message in capsys.readouterr().err
    assert fake.requests == []
    assert (_manifest(), _raws(book)) == (before, old)
    assert not (book / "aplus/rejected").exists()


def test_redo_feature_does_not_turn_pages_into_model_images(
    book: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Książka z kolumnami ze stron: sama flaga nie może kupić grafik wszystkich kolumn."""
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG]) == ExitCode.OK
    assert main(["aplus", ARG, "--redo-feature", "2"]) == ExitCode.VALIDATION_ERROR
    assert "kolumny pokazują strony książki" in capsys.readouterr().err
    assert fake.requests == []


def test_redo_feature_over_the_limit_changes_nothing(
    book: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _old_images(monkeypatch, "--no-qa")
    before, old = _manifest(), _raws(book)
    args = ["aplus", ARG, "--redo-feature", "2", "--no-qa"]
    assert main([*args, "--max-cost", str(before["cost_usd"])]) == ExitCode.BUDGET_EXCEEDED
    assert (_manifest(), _raws(book)) == (before, old)


def test_redo_feature_warns_about_other_columns(
    book: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _old_images(monkeypatch, "--no-qa")
    (book / "aplus/raw/features_3.png").unlink()
    fake = _fake_images(monkeypatch)
    assert main(["aplus", ARG, "--redo-feature", "1", "--no-qa"]) == ExitCode.OK
    assert "nowe grafiki dostaną też kolumny 3:" in capsys.readouterr().err
    assert len(fake.requests) == 2


def test_interrupted_redo_does_not_keep_the_old_verdict(
    book: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Kontrola przerwana po zapisaniu nowej grafiki: wpis starej pasuje do nowego pliku,
    ale nie może dać mu jej wyniku."""
    _feature_vision(monkeypatch, lambda text, n: False)
    _old_images(monkeypatch, "--qa")
    fake = _fake_images(monkeypatch)

    def broken(image_png: bytes, instructions: str) -> dict[str, Any]:
        raise ProviderError("brak środków")

    monkeypatch.setattr(
        cli, "create_vision_provider", lambda name, model: FakeVisionProvider(broken)
    )
    assert main(["aplus", ARG, "--redo-feature", "2"]) == ExitCode.PROVIDER_ERROR
    assert f"kdp-studio aplus {ARG} --feature-images" in capsys.readouterr().err
    assert [e["qa"] is None for e in _manifest()["aplus"]["feature_images"]] == [False, True, False]

    vision = _feature_vision(monkeypatch, lambda text, n: False)
    assert main(["aplus", ARG, "--feature-images", "--qa"]) == ExitCode.OK
    assert len(vision.calls) == 1  # nowa grafika sprawdzona
    assert len(fake.requests) == 1  # bez płacenia za nią drugi raz
    assert all(e["qa"]["pass"] for e in _manifest()["aplus"]["feature_images"])


def test_marker_themes_match_the_single_sided_spread(repo_config: AppConfig) -> None:
    """Obrazek w druku jednostronnym leży na prawej stronie, pusta strona po lewej: tak samo
    musi go pokazać grafika z motywu, który przejmuje fakt o druku jednostronnym."""
    themes = [
        t
        for age in repo_config.ages.values()
        for t in age.aplus_features
        if t.fact == "single_sided" and "open" in t.scene
    ]
    assert len(themes) == 4  # wczesnoszkolne, szkolne, nastolatki, dorosli
    for theme in themes:
        assert "right-hand page is the coloring page" in theme.scene
        assert "left-hand page is completely blank" in theme.scene
        assert any("right-hand page" in c for c in theme.checks)
        assert "slipped under the right-hand page" in theme.scene  # podkładka (FR-23)
        assert any("slipped under" in c for c in theme.checks)
        assert "uncapped" not in theme.scene  # kontrola odrzucała markery z zatyczkami


def test_page_format_names_the_book_proportions() -> None:
    assert page_format((8.5, 8.5)).startswith("every page is square (8.5 × 8.5 in)")
    assert "twice as wide as it is tall" in page_format((8.5, 8.5))
    letter = page_format((8.5, 11.0))
    assert letter.startswith("every page is portrait, 8.5 × 11 in (width : height = 0.77)")
    assert "1.55 times as wide" in letter


def test_feature_qa_allows_figurines_and_perspective() -> None:
    """Kalibracja na książce z Mikołajem (30.11.2026): figurki i nadruki z postaciami to nie
    ludzie, a perspektywa otwartej książki to nie zły format."""
    from kdp_studio.pipeline.aplus_qa import qa_instructions

    theme = load_config().ages["wczesnoszkolne"].aplus_features[2]
    text = qa_instructions(theme, "Santa sweeping a chimney", (8.5, 8.5))
    assert "Santa or an elf on a mug" in text and "are not people and are fine" in text
    assert "allowing for perspective" in text and "tall portrait pages in a square book" in text
    assert "may stand nearby" in theme.scene


def test_aplus_text_prompt_states_the_alt_text_length() -> None:
    """Model pisał teksty alternatywne po 118–154 znaki, a pole przyjmuje 99."""
    from kdp_studio.pipeline import aplus_text

    assert "at most {alt_text} characters" in aplus_text.SYSTEM
    assert "{alt_words} words" in aplus_text.SYSTEM


# --- Poprawki tekstów z UI (FR-25, UI-7) -----------------------------------------------------


def _texts_request(data: dict[str, Any], sha: str | None) -> SaveAplusTextsRequest:
    return SaveAplusTextsRequest(book=BOOK_DIR, texts=data, expected_sha256=sha)


def test_saved_texts_are_kept_by_the_next_aplus(book: Path, text: FakeTextProvider) -> None:

    assert main(["aplus", ARG]) == ExitCode.OK
    texts = read_aplus_texts(BOOK_DIR, open_book(BOOK_DIR).manifest)
    assert texts.copy is not None and not texts.edited and not texts.errors
    data = texts.copy.model_dump(mode="json")
    data["header_fan"]["headline"] = "Dinosaurs for Little Hands"
    data["features"]["columns"][0]["body"] = "Buy now! " + "x" * 1200
    progress = RecordedProgress()
    result = save_aplus_texts(load_config(), _texts_request(data, texts.sha256), progress)
    assert any("kolejny krok A+ go skróci" in line for line in result.warnings)
    assert any("teksty A+:" in line for line in result.warnings)  # „Buy now” to wezwanie
    assert progress.warnings == result.warnings
    after = read_aplus_texts(BOOK_DIR, open_book(BOOK_DIR).manifest)
    assert after.edited and after.sha256 == result.sha256
    assert after.copy is not None and after.copy.header_fan is not None
    assert after.copy.header_fan.headline == "Dinosaurs for Little Hands"

    calls = _aplus_calls(text)
    assert main(["aplus", ARG]) == ExitCode.OK
    assert _aplus_calls(text) == calls  # poprawione ręcznie: bez nowych tekstów od modelu
    manifest = _manifest()
    assert manifest["aplus"]["texts"]["header_fan"]["headline"] == "Dinosaurs for Little Hands"
    assert "Dinosaurs for Little Hands" in (BOOK_DIR / "aplus.html").read_text(encoding="utf-8")


def test_saving_texts_refuses_bad_data_and_a_changed_file(book: Path) -> None:

    config = load_config()
    with pytest.raises(DataError, match="najpierw kdp-studio aplus"):
        save_aplus_texts(config, _texts_request({}, None), RecordedProgress())
    assert main(["aplus", ARG]) == ExitCode.OK
    path = BOOK_DIR / "aplus" / "texts.yaml"
    before = path.read_bytes()
    texts = read_aplus_texts(BOOK_DIR, open_book(BOOK_DIR).manifest)
    with pytest.raises(DataError, match=r"header_fan\.headline"):
        bad = {"header_fan": {"headline": ["not", "text"]}}
        save_aplus_texts(config, _texts_request(bad, texts.sha256), RecordedProgress())
    with pytest.raises(DataError, match="zmienił się od otwarcia strony"):
        save_aplus_texts(config, _texts_request({}, "0" * 64), RecordedProgress())
    assert path.read_bytes() == before

    path.write_text("header_fan: [", encoding="utf-8")
    broken = read_aplus_texts(BOOK_DIR, open_book(BOOK_DIR).manifest)
    assert broken.copy is None and broken.edited and "zły format tekstów A+" in broken.errors[0]
