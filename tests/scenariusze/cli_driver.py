"""Sterownik CLI (NFR-14): `cli.main([...])` w procesie testu, z fałszywymi dostawcami."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

from kdp_studio.cli import ExitCode, main
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import MANIFEST_FILE, ManifestWriter, sha256_bytes
from kdp_studio.pipeline.pdf import read_bilevel_pages
from tests.conftest import llm_ideas_response
from tests.scenariusze.driver import BookState, PageState, Price, Result
from tests.scenariusze.fakes import Fakes

OUTPUT_DIR = Path("output")
PRICE_LINE = re.compile(
    r"Koszt druku: (?P<cost>[\d.]+) (?P<currency>[A-Z]{3}) .*"
    r"Cena minimalna: (?P<minimum>[\d.]+) (?P=currency)\."
)


def file_sha256(path: Path) -> str | None:
    return sha256_bytes(path.read_bytes()) if path.is_file() else None


class CliDriver:
    def __init__(self, capsys: pytest.CaptureFixture[str], fakes: Fakes) -> None:
        self._capsys = capsys
        self._fakes = fakes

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
        # Model łamie tu zakaz imion w scenach, więc imię musi usunąć program.
        response = llm_ideas_response(300)
        for page in response["pages"]:
            page.update(scene=f"{name}: {page['scene']}", cast=[name])
        self._fakes.answer("_LLMIdeas", response)
        path = Path("bohater.md")
        path.write_text(f"# Look\n{look}\n\n# Name\n{name}\n", encoding="utf-8")
        args = ["generate", "--theme", theme, "--pages", str(pages), "--character", f"@{path}"]
        return self._run(*args, "--age", "przedszkole", "--style", "kawaii")

    def redo_pages(self, pages: list[int]) -> Result:
        # Do czasu `images --redo` (#89) użytkownik zaznacza strony w manifeście (FR-17).
        book = self._book_dir()
        path = book / MANIFEST_FILE
        data = json.loads(path.read_text(encoding="utf-8"))
        for page in data["pages"]:
            if page["page"] in pages:
                page["action"] = "regenerate"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return self._run("images", str(book))

    def finish_book(self) -> Result:
        return self._run("finalize", str(self._book_dir()))

    def book_price(self, market: str) -> Price:
        result = self._run("price", str(self._book_dir()), "--market", market)
        match = PRICE_LINE.search(result.output)
        if result.code != ExitCode.OK or match is None:
            raise RuntimeError(f"brak ceny w wyniku `price`:\n{result.output}")
        return Price(Decimal(match["cost"]), Decimal(match["minimum"]), match["currency"])

    def book_state(self) -> BookState | None:
        book = self._find_book()
        if book is None:
            return None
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
        )

    def api_calls(self) -> int:
        return self._fakes.calls()

    def _run(self, *args: str) -> Result:
        self._capsys.readouterr()  # tylko komunikaty tego polecenia
        code = ExitCode(main(list(args)))
        captured = self._capsys.readouterr()
        return Result(code, captured.out + captured.err)

    def _find_book(self) -> Path | None:
        books = [p for p in OUTPUT_DIR.iterdir() if p.is_dir()] if OUTPUT_DIR.is_dir() else []
        if len(books) > 1:
            raise RuntimeError(f"scenariusz ma więcej niż jedną książkę: {books}")
        return books[0] if books else None

    def _book_dir(self) -> Path:
        book = self._find_book()
        if book is None:
            raise RuntimeError("scenariusz nie ma jeszcze książki")
        return book
