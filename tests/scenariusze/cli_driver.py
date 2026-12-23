"""Sterownik CLI (NFR-14): `cli.main([...])` w procesie testu, z fałszywymi dostawcami."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.aplus import APLUS_DIR, TEXTS_FILE
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.listing import DESCRIPTION_FILE
from kdp_studio.pipeline.manifest import MANIFEST_FILE, Manifest, ManifestWriter, sha256_bytes
from kdp_studio.pipeline.output import IDEAS_FILE
from kdp_studio.pipeline.pdf import read_bilevel_pages
from kdp_studio.pipeline.plan import CALL_LABELS
from tests.conftest import (
    banner_texts_response,
    keyword_entries,
    llm_ideas_response,
    more_ideas,
    scene_tags,
)
from tests.scenariusze.driver import (
    NEW_IDEA_SCENE,
    BookState,
    IdeasPlan,
    PageState,
    Plan,
    Price,
    Result,
)
from tests.scenariusze.fakes import Fakes

OUTPUT_DIR = Path("output")
PRICE_LINE = re.compile(
    r"Koszt druku: (?P<cost>[\d.]+) (?P<currency>[A-Z]{3}) .*"
    r"Cena minimalna: (?P<minimum>[\d.]+) (?P=currency)\."
)


# Nowe pomysły od fałszywego modelu tekstu przy dodawaniu stron (FR-32), z zapasem na każdą
# liczbę stron ze scenariuszy.
MORE_IDEAS: dict[str, Any] = {"pages": more_ideas(20)}

# Odpowiedź modelu tekstu w kroku A+ (FR-24): nagłówki, kolumny i teksty alternatywne.
# Nowe słowa kluczowe od fałszywego modelu tekstu (`keywords`).
NEW_KEYWORDS = [
    "dinosaur coloring book for toddlers",
    "coloring book for kids ages 2-4",
    "preschool coloring book",
    "birthday gifts for dino fans",
    "big dinosaur coloring pages",
    "jungle dinosaur coloring book",
    "volcano coloring pages",
]
APLUS_TEXTS: dict[str, Any] = {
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
        {"image": "header_pages", "text": "Three inside pages fanned out"},
        {"image": "overlay_facts", "text": "A row of three dinosaur coloring pages"},
        {"image": "features_1", "text": "Coloring page with a dinosaur by a volcano"},
        {"image": "features_2", "text": "Coloring page with two dinosaurs playing"},
        {"image": "features_3", "text": "Coloring page with a baby dinosaur hatching"},
    ],
}


def file_sha256(path: Path) -> str | None:
    return sha256_bytes(path.read_bytes()) if path.is_file() else None


def text_of(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def new_ideas_response(count: int) -> dict[str, Any]:
    """Odpowiedź modelu przy wymianie pomysłów: pierwszy ma scenę `NEW_IDEA_SCENE`."""
    scenes = [NEW_IDEA_SCENE] + [
        f"A dinosaur paints a fence number {n}" for n in range(2, count + 1)
    ]
    return {
        "pages": [
            {"title": f"Kite {n}", "scene": scene, "elements": ["kite"], **scene_tags()}
            for n, scene in enumerate(scenes, start=1)
        ]
    }


def cover_thumb_px(book: Path, manifest: Manifest) -> int | None:
    """Szerokość miniaturki przodu, którą zapisała okładka (#135)."""
    files = None if manifest.cover is None else manifest.cover.files
    path = None if files is None or files.thumb is None else book / files.thumb
    if path is None or not path.is_file():
        return None
    with Image.open(path) as img:
        return int(img.width)


def metadata_of(book: Path) -> dict[str, Any]:
    path = book / IDEAS_FILE
    if not path.is_file():
        return {}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))["book"]
    return data


def aplus_headline(manifest: Manifest) -> str | None:
    """Nagłówek modułu z okładkami, który zapisał ostatni krok A+."""
    header = None if manifest.aplus is None else manifest.aplus.texts.header_fan
    return None if header is None else header.headline


def aplus_modules(manifest: Manifest) -> tuple[str, ...]:
    """Moduły z grafikami z ostatniego kroku A+ (bez pominiętych)."""
    return (
        () if manifest.aplus is None else tuple(m.name for m in manifest.aplus.modules if m.files)
    )


def _is_copy(book: Path) -> bool:
    path = book / MANIFEST_FILE
    return path.is_file() and json.loads(path.read_text(encoding="utf-8"))["source"] is not None


def ideas_with_name(name: str) -> dict[str, Any]:
    """Pomysły z bohaterem na każdej stronie. Model łamie tu zakaz imion w scenach, więc imię
    musi usunąć program (FR-27)."""
    response = llm_ideas_response(300)
    for page in response["pages"]:
        page.update(scene=f"{name}: {page['scene']}", cast=[name])
    return response


class CliDriver:
    def __init__(self, capsys: pytest.CaptureFixture[str], fakes: Fakes) -> None:
        self._capsys = capsys
        self._fakes = fakes
        self._last_stdout = ""

    def new_book(
        self, theme: str, pages: int, *, max_cost: str | None = None, strict: bool = False
    ) -> Result:
        args = ["generate", "--theme", theme, "--pages", str(pages)]
        args += ["--age", "przedszkole", "--style", "kawaii"]
        if max_cost is not None:
            args += ["--max-cost", max_cost]
        if strict:
            args.append("--strict")
        return self._run(*args)

    def new_book_from_scenes(self, theme: str, scenes: list[str]) -> Result:
        path = Path("sceny.yaml")
        data = [{"title": f"Scena {i}", "scene": scene} for i, scene in enumerate(scenes, 1)]
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        args = ["generate", "--theme", theme, "--scenes", str(path)]
        return self._run(*args, "--age", "przedszkole", "--style", "kawaii")

    def new_book_with_character(self, theme: str, pages: int, name: str, look: str) -> Result:
        self._fakes.answer("_LLMIdeas", ideas_with_name(name))
        path = Path("bohater.md")
        path.write_text(f"# Look\n{look}\n\n# Name\n{name}\n", encoding="utf-8")
        args = ["generate", "--theme", theme, "--pages", str(pages), "--character", f"@{path}"]
        return self._run(*args, "--age", "przedszkole", "--style", "kawaii")

    def redo_pages(self, pages: list[int]) -> Result:
        return self._run("images", str(self._book_dir()), "--redo", ",".join(map(str, pages)))

    def plan_redo_pages(self, pages: list[int]) -> Plan:
        book = str(self._book_dir())
        redo = ",".join(map(str, pages))
        result = self._run("images", book, "--redo", redo, "--plan", "--json")
        if result.code != ExitCode.OK:
            raise RuntimeError(f"plan nie powstał (kod {result.code}):\n{result.output}")
        data = json.loads(self._last_stdout)
        units = {c["unit_cost_usd"] for i in data["items"] for c in i["calls"]}
        if len(units) != 1:
            raise RuntimeError(f"plan bez jednej ceny grafiki: {units}")
        return Plan(
            pages=[int(item["name"].removeprefix("page_")) for item in data["items"]],
            cost_usd=data["cost_usd"],
            unit_cost_usd=units.pop(),
            limit_usd=data["limit_usd"],
        )

    def redo_ideas(self, pages: list[int]) -> Result:
        ids = self._idea_ids(pages)
        self._fakes.answer("_LLMMoreIdeas", new_ideas_response(len(ids)))
        return self._run("ideas", str(self._book_dir()), "--redo", ",".join(ids))

    def plan_redo_ideas(self, pages: list[int]) -> IdeasPlan:
        book = str(self._book_dir())
        ids = ",".join(self._idea_ids(pages))
        result = self._run("ideas", book, "--redo", ids, "--plan", "--json")
        if result.code != ExitCode.OK:
            raise RuntimeError(f"plan nie powstał (kod {result.code}):\n{result.output}")
        data = json.loads(self._last_stdout)
        return IdeasPlan(
            pages=self._pages_of([i for item in data["items"] for i in item["name"].split(", ")]),
            call_kinds={CALL_LABELS[c["kind"]] for item in data["items"] for c in item["calls"]},
            cost_usd=data["cost_usd"],
        )

    def change_limit(self, limit: str) -> Result:
        """Jak użytkownik CLI: `--max-cost` przy następnym kroku; gotowa książka nie ma
        brakujących grafik, więc `images` niczego nie generuje, a tylko zapisuje limit."""
        return self._run("images", str(self._book_dir()), "--max-cost", limit)

    def rename_book(self, title: str) -> Result:
        """Jak użytkownik CLI: poprawka w ideas.json w edytorze; opis złoży `finalize`."""
        path = self._book_dir() / IDEAS_FILE
        data = json.loads(path.read_text(encoding="utf-8"))
        data["book"]["title"] = title
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        return Result(ExitCode.OK, "")

    def _idea_ids(self, pages: list[int]) -> list[str]:
        """Pomysły stron z manifestu gotowej książki."""
        manifest = ManifestWriter.load(self._book_dir()).manifest
        by_page = {page.page: page.idea_id for page in manifest.pages}
        missing = [page for page in pages if page not in by_page]
        if missing:
            raise RuntimeError(f"książka nie ma stron {missing}")
        return [by_page[page] for page in pages]

    def _pages_of(self, ids: list[str]) -> list[int]:
        manifest = ManifestWriter.load(self._book_dir()).manifest
        by_idea = {page.idea_id: page.page for page in manifest.pages}
        return [by_idea[i] for i in ids]

    def finish_book(self) -> Result:
        return self._run("finalize", str(self._book_dir()))

    def make_cover(self, front_page: int, *, force: bool = False) -> Result:
        book = str(self._book_dir())
        args = ["--cover-page", str(front_page), "--no-color", "--no-select-pages"]
        return self._run("cover", book, *args, *(["--force"] if force else []))

    def mark_published(self, asin: str) -> Result:
        return self._run("published", str(self._book_dir()), "--asin", asin)

    def add_reserve_ideas(self, count: int) -> None:
        path = self._book_dir() / IDEAS_FILE
        ideas = json.loads(path.read_text(encoding="utf-8"))
        first = len(ideas["pages"]) + 1
        for number, idea in enumerate(more_ideas(count, 500), start=first):
            ideas["pages"].append({"id": f"idea_{number:02d}", **idea})
        path.write_text(json.dumps(ideas), encoding="utf-8")

    def add_pages(self, count: int) -> Result:
        self._fakes.answer("_LLMMoreIdeas", MORE_IDEAS)
        return self._run("pages", str(self._book_dir()), "--add", str(count))

    def continue_book(self) -> Result:
        book = str(self._book_dir())
        result = self._run("images", book)
        if result.code != ExitCode.OK:
            return result
        return self._run("finalize", book)

    def market_copy(self, market: str) -> Result:
        return self._run("market-copy", str(self._book_dir()), "--market", market)

    def new_keywords(self) -> Result:
        self._fakes.answer("_LLMKeywords", {"keywords": keyword_entries(NEW_KEYWORDS)})
        return self._run("keywords", str(self._book_dir()))

    def _answer_aplus(self) -> None:
        self._fakes.answer("_AplusTexts", APLUS_TEXTS)
        self._fakes.answer("_AplusBannerTexts", banner_texts_response())

    def make_aplus(self, layout: str | None = None) -> Result:
        self._answer_aplus()
        chosen = [] if layout is None else ["--layout", layout]
        return self._run("aplus", str(self._book_dir()), "--no-qa", *chosen)

    def edit_aplus_headline(self, headline: str) -> Result:
        """Jak użytkownik CLI: poprawka w aplus/texts.yaml w edytorze."""
        path = self._book_dir() / APLUS_DIR / TEXTS_FILE
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data["header_fan"]["headline"] = headline
        path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
        return Result(ExitCode.OK, "")

    def book_price(self, market: str) -> Price:
        result = self._run("price", str(self._book_dir()), "--market", market)
        match = PRICE_LINE.search(result.output)
        if result.code != ExitCode.OK or match is None:
            raise RuntimeError(f"brak ceny w wyniku `price`:\n{result.output}")
        return Price(Decimal(match["cost"]), Decimal(match["minimum"]), match["currency"])

    def forget_price(self) -> None:
        writer = ManifestWriter.load(self._book_dir())
        writer.manifest.pricing = None
        writer.save()

    def book_state(self) -> BookState | None:
        book = self._find_book()
        return None if book is None else self._state_of(book)

    def copy_state(self) -> BookState | None:
        copies = [book for book in self._books() if _is_copy(book)]
        if len(copies) > 1:
            raise RuntimeError(f"scenariusz ma więcej niż jedną kopię: {copies}")
        return self._state_of(copies[0]) if copies else None

    def _state_of(self, book: Path) -> BookState:
        metadata = metadata_of(book)
        manifest = ManifestWriter.load(book).manifest
        interior = book / INTERIOR_FILE
        return BookState(
            status=manifest.status,
            error=manifest.error,
            cost_usd=manifest.cost_usd,
            pages={
                page.page: PageState(
                    status=page.status,
                    raw=file_sha256(book / "raw" / f"{page.name}.png"),
                    final=file_sha256(book / f"{page.name}.png"),
                    prompt=page.prompt,
                )
                for page in manifest.pages
            },
            interior_pages=(
                len(read_bilevel_pages(interior.read_bytes())) if interior.is_file() else None
            ),
            saved_min_price=None if manifest.pricing is None else manifest.pricing.min_price,
            description=text_of(book / DESCRIPTION_FILE),
            cover_front=None if manifest.cover is None else manifest.cover.front_page,
            cover_phrase=(
                None
                if manifest.cover is None or manifest.cover.title_layout is None
                else manifest.cover.title_layout.phrase
            ),
            cover_thumb_px=cover_thumb_px(book, manifest),
            aplus_headline=aplus_headline(manifest),
            aplus_layout=None if manifest.aplus is None else manifest.aplus.layout,
            aplus_modules=aplus_modules(manifest),
            published_asin=None if manifest.published is None else manifest.published.asin,
            keywords=tuple(metadata.get("keywords", ())),
            title=metadata.get("title"),
        )

    def api_calls(self) -> int:
        return self._fakes.calls()

    def _run(self, *args: str) -> Result:
        self._capsys.readouterr()  # tylko komunikaty tego polecenia
        code = ExitCode(main(list(args)))
        captured = self._capsys.readouterr()
        self._last_stdout = captured.out
        return Result(code, captured.out + captured.err)

    def _books(self) -> list[Path]:
        return [p for p in OUTPUT_DIR.iterdir() if p.is_dir()] if OUTPUT_DIR.is_dir() else []

    def _find_book(self) -> Path | None:
        """Książka scenariusza; kopię na inny rynek (FR-29) zwraca `copy_state()`."""
        books = [book for book in self._books() if not _is_copy(book)]
        if len(books) > 1:
            raise RuntimeError(f"scenariusz ma więcej niż jedną książkę: {books}")
        return books[0] if books else None

    def _book_dir(self) -> Path:
        book = self._find_book()
        if book is None:
            raise RuntimeError("scenariusz nie ma jeszcze książki")
        return book
