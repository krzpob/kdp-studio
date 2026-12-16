"""FR-25, UI-6 i UI-10: stan kroków kreatora z plików książki i plik parametrów z formularza
(FR-20), także z bohaterami (FR-27) i własnymi scenami (FR-26)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from kdp_studio.book_input import (
    BookInput,
    BookInputError,
    CoverInput,
    SectionInput,
    character_text,
    load_book_file,
    load_character,
    read_scenes,
)
from kdp_studio.cli import ExitCode, main
from kdp_studio.models import Character
from kdp_studio.pipeline.interior import INTERIOR_FILE
from kdp_studio.pipeline.manifest import CoverInfo, Manifest
from kdp_studio.services.common import open_book, read_config
from kdp_studio.services.errors import DataError
from kdp_studio.services.new_book import (
    NewBookRequest,
    check_new_book,
    new_book_plan,
    write_book_file,
)
from kdp_studio.services.state import current_step, wizard_steps
from tests.scenariusze.service_driver import RecordedProgress
from tests.test_cli import BOOK_DIR, fake_text_provider  # noqa: F401  (autouse)

IDEAS = ["ideas", "--theme", "Dinozaury", "--age", "przedszkole", "--style", "kawaii"]
FINALIZE = ["finalize", str(BOOK_DIR)]
LOOK = "a small ginger kitten with a blue scarf"


def _steps(manifest: Manifest, interior_pdf: bool = True) -> dict[str, str]:
    return {step.key: step.status for step in wizard_steps(manifest, interior_pdf)}


def _current(manifest: Manifest) -> str | None:
    step = current_step(wizard_steps(manifest))
    return None if step is None else step.key


def _manifest() -> Manifest:
    return open_book(BOOK_DIR).manifest


def test_steps_follow_the_book_files() -> None:
    assert main([*IDEAS, "--pages", "12"]) == ExitCode.OK
    manifest = _manifest()
    # Testowe ustawienia: strony wstępne i okładka nie są krokami nowej książki.
    assert _steps(manifest) == {
        "ideas": "done",
        "images": "todo",
        "front-matter": "skipped",
        "finalize": "todo",
        "cover": "skipped",
    }
    assert _current(manifest) == "images"

    assert main(["images", str(BOOK_DIR)]) == ExitCode.OK
    assert _current(_manifest()) == "finalize"

    assert main(FINALIZE) == ExitCode.OK
    manifest = _manifest()
    assert _steps(manifest)["finalize"] == "done" and _current(manifest) is None

    # Nowa grafika strony cofa ją przed obróbkę, więc składanie znów czeka.
    manifest.pages[0].status = "raw_ok"
    assert _steps(manifest)["images"] == "done" and _current(manifest) == "finalize"
    manifest.pages[0].status = "failed"
    assert _current(manifest) == "images"


def test_finalize_needs_the_interior_pdf() -> None:
    assert main([*IDEAS, "--pages", "12"]) == ExitCode.OK
    assert main(["images", str(BOOK_DIR)]) == ExitCode.OK
    assert main(FINALIZE) == ExitCode.OK
    manifest = _manifest()
    assert (BOOK_DIR / INTERIOR_FILE).is_file()
    manifest.interior = None
    assert _steps(manifest)["finalize"] == "todo"
    assert _steps(manifest, interior_pdf=False)["finalize"] == "done"  # interior.pdf: false


def test_front_matter_and_cover_steps_when_the_book_wants_them() -> None:
    assert main([*IDEAS, "--pages", "12"]) == ExitCode.OK
    assert main(["images", str(BOOK_DIR)]) == ExitCode.OK
    manifest = _manifest()
    manifest.input.front_matter = SectionInput(enabled=True)
    manifest.input.cover = CoverInput(enabled=True)
    assert _steps(manifest)["front-matter"] == "todo" and _current(manifest) == "front-matter"
    manifest.input.copyright_owner = None  # książka sprzed FR-23: bez stron wstępnych
    assert _steps(manifest)["front-matter"] == "skipped"

    writer = open_book(BOOK_DIR)
    writer.manifest.input.front_matter = SectionInput(enabled=True)
    writer.manifest.input.cover = CoverInput(enabled=True)
    writer.save()
    assert main(["front-matter", str(BOOK_DIR)]) == ExitCode.OK
    assert main(FINALIZE) == ExitCode.OK
    manifest = _manifest()
    assert _steps(manifest)["front-matter"] == "done" and _current(manifest) == "cover"
    cover = CoverInfo(
        status="failed",
        geometry={},
        front_page="page_01",
        thumbnails=[],
        selection="default",
        title="T",
        subtitle="P",
        spine_text=False,
    )
    manifest.cover = cover
    assert _current(manifest) == "cover"  # nieudana okładka to krok do powtórzenia
    manifest.cover = cover.model_copy(update={"status": "qa_failed"})
    assert _current(manifest) is None  # pliki są, ostrzeżenie QA widać w książce


# --- Formularz nowej książki: kontrole, plan i plik parametrów ----------------------------------


def _form(**values: object) -> BookInput:
    data: dict[str, object] = {
        "theme": "Kotki w kuchni",
        "age": "przedszkole",
        "style": "kawaii",
        "pages": 12,
        "output_dir": "output",
        "front_matter": {"enabled": True},
        "cover": {"enabled": False},
    }
    data.update(values)
    return BookInput.model_validate(data)


def test_checks_name_the_form_fields_without_writing() -> None:
    config = read_config()
    request = NewBookRequest(values=_form(theme=None, age=None, pages=500))
    with pytest.raises(DataError) as error:
        check_new_book(config, request, RecordedProgress())
    lines = error.value.errors
    assert any(line.startswith("--theme:") for line in lines)
    assert any(line.startswith("--age:") for line in lines)
    assert any(line.startswith("--pages:") for line in lines)
    assert not Path("output").exists()


def test_plan_of_a_new_book() -> None:
    plan = new_book_plan(read_config(), NewBookRequest(values=_form()), RecordedProgress())
    assert [item.name for item in plan.items] == ["pomysły", "weryfikacja"]
    assert plan.book == str(Path("output/kotki_w_kuchni_przedszkole_kawaii_letter"))
    assert plan.book_cost_usd == 0 and plan.cost_usd > 0
    assert not Path("output").exists()


def test_book_file_round_trip() -> None:
    """Plik z formularza czyta `--config-file` jak plik pisany ręcznie (FR-20)."""
    values = _form(output_dir=str(Path("output").resolve()), max_cost=2.5)
    path = write_book_file(Path("ksiazki/kotki.yaml"), values)
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["output_dir"] == "../output"  # względem pliku, jak w przykładach FR-20
    assert "strict" not in data  # puste pola formularza to „nie podano”
    loaded = load_book_file(path)
    assert Path(str(loaded.input.output_dir)).resolve() == Path("output").resolve()
    assert loaded.input.model_copy(update={"output_dir": None}) == values.model_copy(
        update={"output_dir": None}
    )
    # Ten sam plik w CLI: krok 1 bez żadnej flagi poza plikiem.
    assert main(["ideas", "--config-file", str(path)]) == ExitCode.OK
    manifest = open_book(Path("output/kotki_w_kuchni_przedszkole_kawaii_letter")).manifest
    assert manifest.input.theme == "Kotki w kuchni" and manifest.input.max_cost == 2.5
    assert manifest.input.config_file is not None
    assert Path(manifest.input.config_file.path) == path


# --- UI-10: pliki bohaterów i scen, odnośniki do biblioteki, plan własnych scen ---------------


def test_character_file_round_trip(tmp_path: Path) -> None:
    character = Character(look=LOOK, name="Feliks", personality="curious and brave")
    path = tmp_path / "feliks.md"
    path.write_text(character_text(character), encoding="utf-8")
    assert path.read_text(encoding="utf-8").startswith("# Look\n")
    assert load_character(path) == character
    path.write_text(character_text(Character(look=LOOK)), encoding="utf-8")
    assert "# Name" not in path.read_text(encoding="utf-8")
    assert load_character(path) == Character(look=LOOK)


def test_scenes_from_bytes_report_the_file_name() -> None:
    raw = yaml.safe_dump([{"title": "Las", "scene": "Lisek w lesie"}]).encode()
    assert read_scenes(raw, "sceny.yaml")[0].title == "Las"
    with pytest.raises(BookInputError, match=r"sceny\.yaml: scena 1"):
        read_scenes(yaml.safe_dump([{"title": "Las"}]).encode(), "sceny.yaml")


def test_book_file_points_to_library_characters(tmp_path: Path) -> None:
    library = tmp_path / "postacie"
    library.mkdir()
    file = library / "feliks.md"
    feliks = Character(look=LOOK, name="Feliks")
    file.write_text(character_text(feliks), encoding="utf-8")
    other = Character(look="a tall grey owl")
    values = _form_input().model_copy(update={"characters": [feliks, other]})
    path = write_book_file(tmp_path / "ksiazki" / "lisy.yaml", values, [file, None])
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert data["characters"] == [{"file": "../postacie/feliks.md"}, {"look": "a tall grey owl"}]
    assert load_book_file(path).input.characters == [feliks, other]


def test_plan_for_own_scenes_translates_them() -> None:
    scenes = read_scenes(
        yaml.safe_dump([{"title": f"S{i}", "scene": f"Scena {i}"} for i in range(1, 25)]).encode(),
        "sceny.yaml",
    )
    values = _form_input().model_copy(update={"scenes": scenes, "pages": None})
    plan = new_book_plan(read_config(), NewBookRequest(values=values), RecordedProgress())
    assert plan.items[0].name == "tłumaczenie scen"
    assert "24 własne sceny" in plan.items[0].reason


def _form_input() -> BookInput:
    return BookInput(
        theme="Lisy", age="przedszkole", style="kawaii", pages=24, output_dir=str(Path("output"))
    )
