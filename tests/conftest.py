from __future__ import annotations

import json
import re
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from kdp_studio import cli
from kdp_studio.config import CMYK_PROFILE_ENV, DEFAULT_CONFIG_DIR, AppConfig, load_config
from kdp_studio.providers.base import TextProvider
from kdp_studio.providers.fake import FakeImageProvider, FakeTextProvider, FakeVisionProvider

# NFR-14: tagi scenariuszy i kroki są wtyczkami, bo pytest-bdd rejestruje kroki jako fixture'y
# modułu (`import *` by je pominął), a pytest czyta `pytest_plugins` tylko z głównego conftest.
pytest_plugins = ["pytester", "tests.scenariusze.tags", "tests.scenariusze.steps.book"]

ConfigDirFactory = Callable[..., Path]

TEST_DPI = 30


@pytest.fixture(scope="session")
def repo_config() -> AppConfig:
    """Konfiguracja z katalogu config/ w repozytorium."""
    return load_config(DEFAULT_CONFIG_DIR)


# Ceny modeli fałszywych dostawców (FR-10), USD za 1M tokenów. Przy ich `usage_per_call`:
# wywołanie tekstowe $0.0002, grafika $0.0101, ocena QA $0.00104.
FAKE_PRICES: dict[str, dict[str, float]] = {
    "fake-text": {"input_per_1m": 1.0, "output_per_1m": 2.0},
    "fake-image": {"input_per_1m": 10.0, "output_per_1m": 100.0},
    "fake-vision": {"input_per_1m": 1.0, "output_per_1m": 2.0},
}
FAKE_IMAGE_COST = 0.0101


def fake_settings(**overrides: Any) -> dict[str, Any]:
    """settings.yaml z repozytorium z cenami fałszywych modeli i nadpisanymi kluczami."""
    settings: dict[str, Any] = yaml.safe_load(
        (DEFAULT_CONFIG_DIR / "settings.yaml").read_text(encoding="utf-8")
    )
    settings["api_pricing"]["models"].update(FAKE_PRICES)
    # Testy CLI okładki podają konwerter albo sprawdzają komunikat o braku profilu.
    settings["cover"]["cmyk"]["profile"] = None
    # FR-23: właściciel praw dla strony praw autorskich. Testy sprzed FR-23 liczą strony bez
    # instrukcji (2 strony wstępne) i bez kroku front-matter w generate; testy FR-23 to włączają.
    settings["publisher"]["copyright_owner"] = "Test Owner"
    settings["front_matter"].update(instructions=False, in_generate=False)
    settings.update(overrides)
    return settings


@pytest.fixture
def config_dir(tmp_path: Path) -> ConfigDirFactory:
    """Kopia config/ w tmp_path; argumenty nazwane nadpisują zawartość plików.

    Przykład: config_dir(settings={"front_matter": {"instructions": False}}).
    """

    def factory(**overrides: Any) -> Path:
        target = tmp_path / "config"
        shutil.copytree(DEFAULT_CONFIG_DIR, target, dirs_exist_ok=True)
        for name, data in overrides.items():
            (target / f"{name}.yaml").write_text(
                yaml.safe_dump(data, allow_unicode=True), encoding="utf-8"
            )
        return target

    return factory


def scene_tags(
    subject: str = "dinosaur", characters: int = 1, action: str = "", setting: str = ""
) -> dict[str, Any]:
    """Cechy sceny (FR-03b) w odpowiedzi LLM. Puste czynność i miejsce pomiar pomija."""
    return {"subject": subject, "characters": characters, "action": action, "setting": setting}


def keyword_entries(keywords: list[Any]) -> list[dict[str, Any]]:
    """Słowa kluczowe w schemacie `_LLMKeyword`; samo słowo to słowo odbiorców (bez kontroli)."""
    return [
        k if isinstance(k, dict) else {"phrase": k, "role": "audience", "motifs": []}
        for k in keywords
    ]


def llm_ideas_response(count: int, **book: Any) -> dict[str, Any]:
    """Odpowiedź LLM w kształcie schematu `_LLMIdeas` z `count` różnymi pomysłami.

    Co drugi pomysł ma dwie postacie, a przedmioty się nie powtarzają, więc rozkład
    spełnia limity różnorodności (FR-03b) i nie wywołuje wyrównania.
    """
    response: dict[str, Any] = {
        "book": {
            "title": "Dino Friends",
            "subtitle": "A Coloring Book for Kids Ages 3–5",
            "description": "Big, simple dinosaurs to color.",  # dla testów budujących BookIdeas
            "headline": "Big, friendly <b>dinosaurs</b> for little hands",
            "about": "Simple dinosaur scenes with thick lines to color.",
            "benefits": ["Builds fine motor skills", "Calm, screen-free time"],
            "closing": "A great gift for young dinosaur fans.",
            "keywords": [
                {"phrase": "dinosaur coloring book", "role": "theme", "motifs": ["dinosaur"]},
                "toddler coloring",
            ],
            **book,
        },
        "theme_anchors": [],
        "pages": [
            {
                "title": f"Dinosaur {i}",
                "scene": f"A friendly dinosaur number {i} standing in a meadow",
                "elements": ["dinosaur", f"rock{i}"],
                **scene_tags(characters=2 if i % 2 else 1),
            }
            for i in range(1, count + 1)
        ],
    }
    response["book"]["keywords"] = keyword_entries(response["book"]["keywords"])
    return response


def user_scenes_response(system: str, user: str) -> dict[str, Any]:
    """Odpowiedź `_LLMUserScenes` (FR-26): „tłumaczenie” każdej sceny z promptu i zapas."""
    scenes = [json.loads(line) for line in user.splitlines() if line.startswith('{"number"')]
    return user_scenes_answer(scenes)


def user_scenes_answer(scenes: list[dict[str, Any]]) -> dict[str, Any]:
    """Odpowiedź `_LLMUserScenes` dla scen `{"number", "scene", "elements"}` znanych z góry,
    np. zapisana w pliku dostawcy `fake` dla UI (NFR-14)."""
    base = llm_ideas_response(60)
    return {
        "book": base["book"],
        "theme_anchors": [],
        "scenes": [
            {
                "number": s["number"],
                "scene": f"EN: {s['scene']}",
                "elements": [f"EN: {e}" for e in s["elements"]] or [f"thing{s['number']}"],
                **scene_tags("fox", characters=2),
            }
            for s in scenes
        ],
        "reserve": base["pages"],
    }


def banner_texts_response(**changes: Any) -> dict[str, Any]:
    """Odpowiedź `_AplusBannerTexts` (FR-24, układ `banners`)."""
    return {
        "cover_headline": "Dino Fun Awaits",
        "colored_headline": "From Lines to Colors",
        "pages_headline": "Peek Inside",
        "pages_subheadline": "Volcanoes, eggs and friends",
        "alt_texts": [
            {"image": "banner_cover", "text": "Book cover"},
            {"image": "banner_colored", "text": "A dinosaur page before and after coloring"},
            {"image": "banner_pages", "text": "Three pages"},
        ],
        **changes,
    }


def market_copy_response(**book: Any) -> dict[str, Any]:
    """Odpowiedź `_LLMMarketCopy` (FR-29) po niemiecku, z tłumaczeniem każdego pola A+. Pola,
    których książka nie ma, program pomija."""
    headers = {
        f"{module}.{part}": text
        for module, headline in (
            ("header_fan", "Dinosaurier ausmalen"),
            ("header_pages", "Ein Blick ins Buch"),
        )
        for part, text in (
            ("headline", headline),
            ("subheadline", "Große, freundliche Dinos"),
            ("body", "Jede Seite zeigt einen fröhlichen Dinosaurier."),
        )
    }
    columns = {
        f"features.{i}.{part}": f"{text} {i}"
        for i in range(1, 5)
        for part, text in (("headline", "Dicke Linien"), ("body", "Große Flächen zum Ausmalen"))
    }
    images = [
        "header_fan",
        "header_pages",
        "overlay_facts",
        *(f"features_{i}" for i in range(1, 5)),
    ]
    texts = {
        **headers,
        "overlay_facts.headline": "Das steckt im Buch",
        "features.headline": "Ruhiger Malspaß",
        **columns,
        "banner_cover.headline": "Dinos für dich",
        "banner_colored.headline": "Von Linien zu Farben",
        "banner_pages.headline": "Ein Blick ins Buch",
        "banner_pages.subheadline": "Vulkane, Eier und Freunde",
        "alt.banner_cover": "Buchcover",
        "alt.banner_colored": "Eine Dinoseite vor und nach dem Ausmalen",
        "alt.banner_pages": "Drei Seiten",
        **{f"alt.{key}": f"Ausmalseiten mit Dinosauriern, Bild {key}" for key in images},
    }
    return {
        "book": {
            "title": "Dinos zum Ausmalen",
            "subtitle": "Malbuch für Kinder von 3 bis 5 Jahren",
            "headline": "Große, freundliche <b>Dinosaurier</b> für kleine Hände",
            "about": "Einfache Szenen mit dicken Linien zum Ausmalen.",
            "benefits": ["Fördert die Feinmotorik", "Ruhige Zeit ohne Bildschirm"],
            "closing": "Ein schönes Geschenk für kleine Dino-Fans.",
            "keywords": keyword_entries(
                [
                    {"phrase": "dinosaurier malbuch", "role": "theme", "motifs": ["dinosaur"]},
                    "malbuch kindergarten",
                    "malbuch ab 3 jungen",
                    "malen mädchen 4",
                    "geschenk kinder",
                    "beschäftigung reise",
                    "erstes kritzelbuch",
                ]
            ),
            **book,
        },
        "aplus_texts": [{"id": key, "text": text} for key, text in texts.items()],
    }


REVIEW_ID = re.compile(r"^(idea_\d+) \|", re.MULTILINE)


MORE_COUNT = re.compile(r"Return exactly (\d+) NEW page ideas")
MORE_SCENES = re.compile(r"exactly (\d+) reserve scenes")


def more_ideas(count: int, start: int = 1, subject: str = "dinosaur") -> list[dict[str, Any]]:
    """`count` nowych pomysłów `_LLMPage` o tytułach „Extra N” od `start` (FR-32, `--redo`)."""
    return [
        {
            "title": f"Extra {subject} {i}",
            "scene": f"A {subject} number {i} plays with a kite on a hill",
            "elements": [subject, f"kite{i}"],
            **scene_tags(subject, characters=2 if i % 2 else 1),
        }
        for i in range(start, start + count)
    ]


def more_ideas_response(system: str, user: str) -> dict[str, Any]:
    """Odpowiedź `_LLMMoreIdeas`: tyle nowych pomysłów, ile prosi prompt, różnych od listy
    w prompcie (numeracja za liczbą linii listy)."""
    match = MORE_COUNT.search(user)
    count = int(match[1]) if match else 1
    listed = user.count("\n- ")
    return {"pages": more_ideas(count, listed + 1)}


def more_scenes_response(system: str, user: str) -> dict[str, Any]:
    """Odpowiedź `_LLMMoreScenes` (FR-32 `--add-scenes`): „tłumaczenie” nowych scen i zapas."""
    scenes = [json.loads(line) for line in user.splitlines() if line.startswith('{"number"')]
    match = MORE_SCENES.search(user)
    reserve = int(match[1]) if match else 0
    answer = user_scenes_answer(scenes)
    listed = user.count("\n- ")
    return {"scenes": answer["scenes"], "reserve": more_ideas(reserve, listed + 1, "fox")}


def review_response(user: str, **verdicts: dict[str, Any]) -> dict[str, Any]:
    """Werdykty weryfikacji dla pomysłów z sekcji "Ideas to review"; domyślnie `ok`."""
    pending = user.split("Ideas to review:", 1)[1]
    result = []
    for idea_id in REVIEW_ID.findall(pending):
        verdict = {
            "id": idea_id,
            "verdict": "ok",
            "reason": "",
            "revised_title": "",
            "revised_scene": "",
            "revised_elements": [],
            "revised_subject": "",
            "revised_characters": 0,
            "revised_action": "",
            "revised_setting": "",
        }
        verdict.update(verdicts.get(idea_id, {}))
        result.append(verdict)
    return {"verdicts": result}


def approve_all(system: str, user: str) -> dict[str, Any]:
    return review_response(user)


def use_test_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_dir: ConfigDirFactory,
    settings: dict[str, Any],
) -> None:
    """Kopia config/ i katalog roboczy w tmp_path, także dla procesów uruchomionych w teście.

    Formaty mają te same wymiary w calach, ale 30 DPI zamiast 300, żeby obróbka
    setek stron w testach CLI trwała ułamek sekundy. Pełną rozdzielczość sprawdza
    tests/test_postprocess.py.
    """
    formats = yaml.safe_load((DEFAULT_CONFIG_DIR / "formats.yaml").read_text(encoding="utf-8"))
    for fmt in formats.values():
        fmt["dpi"] = TEST_DPI
        fmt["page_px"] = [round(side * TEST_DPI) for side in fmt["trim_in"]]
    directory = config_dir(formats=formats, settings=settings)
    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(directory))
    monkeypatch.delenv(CMYK_PROFILE_ENV, raising=False)  # własny profil z .env użytkownika
    monkeypatch.chdir(tmp_path)


def install_fake_cli(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    config_dir: ConfigDirFactory,
    settings: dict[str, Any],
) -> FakeTextProvider:
    """CLI bez sieci i bez zapisu w repo: `use_test_config()` i fałszywi dostawcy w procesie
    testu. Wspólne dla testów CLI i sterownika CLI scenariuszy (NFR-14)."""
    use_test_config(monkeypatch, tmp_path, config_dir, settings)
    provider = FakeTextProvider(
        [llm_ideas_response(300)],
        routes={
            "_Review": approve_all,
            "_LLMUserScenes": user_scenes_response,
            "_LLMMarketCopy": market_copy_response(),
            "_LLMMoreScenes": more_scenes_response,
        },
    )

    def create(name: str, model: str) -> TextProvider:
        return provider

    monkeypatch.setattr(cli, "create_text_provider", create)
    monkeypatch.setattr(cli, "create_image_provider", lambda name, model: FakeImageProvider())

    def no_vision(name: str, model: str) -> FakeVisionProvider:
        raise AssertionError("bez --qa model z wizją nie powinien powstać")

    monkeypatch.setattr(cli, "create_vision_provider", no_vision)
    return provider


# --- FR-15 etap 3: model z wizją przy okładce ---------------------------------------------


class CoverVision:
    """Odpowiedzi modelu z wizją dla `cover`: wybór stron, scena przodu, QA okładki.

    Rozpoznaje wywołanie po instrukcjach. `selection`, `scene` i `verdict` można zmienić
    w teście; `calls` to rodzaje kolejnych wywołań.
    """

    def __init__(self) -> None:
        self.selection: dict[str, Any] = {
            "front": 3,
            "thumbnails": [1, 5, 6],
            "reason": "wyraźny motyw na przodzie",
        }
        self.scene: dict[str, Any] = {
            "has_horizon": False,
            "horizon": 0.0,
            "band_colors": ["#FFFFFF"] * 8,
            "background": "plain white background",
        }
        self.verdict: dict[str, Any] = {"passed": True, "issues": []}
        self.calls: list[str] = []
        self.images: list[bytes] = []
        self.instructions: list[str] = []

    def __call__(self, image_png: bytes, instructions: str) -> dict[str, Any]:
        self.images.append(image_png)
        self.instructions.append(instructions)
        if "contact sheet" in instructions:
            self.calls.append("select")
            return self.selection
        if "paperback cover" in instructions:  # przed sceną: QA też wspomina przód
            self.calls.append("qa")
            return self.verdict
        if "front cover illustration" in instructions:
            self.calls.append("scene")
            return self.scene
        raise AssertionError(f"nieznane wywołanie modelu z wizją: {instructions[:80]}")
