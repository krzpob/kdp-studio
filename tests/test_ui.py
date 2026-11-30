"""FR-25: uruchamianie UI i pliki dla przeglądarki. Bez Streamlita, więc działa bez dodatku `ui`."""

from __future__ import annotations

import io
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from kdp_studio import cli
from kdp_studio.cli import ExitCode, main
from kdp_studio.providers.fake import make_png
from kdp_studio.ui import launch
from kdp_studio.ui.launch import APP, UiArgs, run_ui, streamlit_command
from kdp_studio.ui.media import inline_images, thumbnail

# --- Uruchomienie ----------------------------------------------------------------------------


def test_command_is_local_and_private() -> None:
    command = streamlit_command(UiArgs(Path("output"), "kotki"))
    assert command[:5] == [sys.executable, "-m", "streamlit", "run", str(APP)]
    options = command[5 : command.index("--")]
    assert "--server.address=127.0.0.1" in options
    assert "--browser.gatherUsageStats=false" in options
    assert command[command.index("--") + 1 :] == ["output", "kotki"]
    assert APP.is_file()


@pytest.mark.parametrize("args", [UiArgs(Path("moje książki")), UiArgs(Path("output"), "kotki")])
def test_args_survive_the_command_line(args: UiArgs) -> None:
    assert UiArgs.from_argv(args.to_argv()) == args


def test_ctrl_c_is_a_normal_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(subprocess, "run", interrupt)
    assert run_ui(UiArgs(Path("output"))) == 0


def test_launch_does_not_import_streamlit() -> None:
    """`cli.py` importuje ten moduł także bez dodatku `ui` (NFR-11)."""
    code = f"import sys, kdp_studio.cli, {launch.__name__}; print('streamlit' in sys.modules)"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "False"


# --- Polecenie `kdp-studio ui` ---------------------------------------------------------------


@pytest.fixture
def started(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[UiArgs]:
    """Argumenty, z którymi polecenie uruchomiłoby UI; Streamlit nie musi być zainstalowany."""
    calls: list[UiArgs] = []

    def run(args: UiArgs) -> int:
        calls.append(args)
        return 0

    monkeypatch.setattr(cli, "find_spec", lambda name: object())
    monkeypatch.setattr(cli, "run_ui", run)
    monkeypatch.chdir(tmp_path)
    return calls


def test_ui_without_a_book_opens_the_output_dir(started: list[UiArgs], tmp_path: Path) -> None:
    assert main(["ui"]) == ExitCode.OK
    assert started == [UiArgs((tmp_path / "output").resolve())]


def test_ui_lists_another_output_dir(
    started: list[UiArgs], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    books = tmp_path / "moje książki"
    assert main(["ui", "--output-dir", str(books)]) == ExitCode.VALIDATION_ERROR
    assert "--output-dir: nie ma katalogu" in capsys.readouterr().err

    books.mkdir()
    assert main(["ui", "--output-dir", books.name]) == ExitCode.OK
    assert started == [UiArgs(books.resolve())]

    assert main(["ui", "kotki", "--output-dir", str(books)]) == ExitCode.VALIDATION_ERROR
    assert "nie oba naraz" in capsys.readouterr().err
    assert len(started) == 1


def test_ui_with_a_book_opens_its_parent_dir(
    started: list[UiArgs], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    book = tmp_path / "moje książki" / "kotki"
    book.mkdir(parents=True)
    (book / "manifest.json").write_text("{", encoding="utf-8")  # błąd pokaże strona
    expected = UiArgs(book.parent.resolve(), "kotki")

    assert main(["ui", str(book)]) == ExitCode.OK
    monkeypatch.chdir(book)
    assert main(["ui", "."]) == ExitCode.OK
    assert started == [expected, expected]


def test_ui_needs_a_book_dir(started: list[UiArgs], capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["ui", "nie-ma"]) == ExitCode.VALIDATION_ERROR
    assert "to nie jest katalog książki" in capsys.readouterr().err
    assert started == []


def test_ui_needs_the_extra(
    started: list[UiArgs], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "find_spec", lambda name: None)
    assert main(["ui"]) == ExitCode.VALIDATION_ERROR
    assert "uv sync --extra ui" in capsys.readouterr().err
    assert started == []


def test_ui_reports_a_failed_start(started: list[UiArgs], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "run_ui", lambda args: 2)
    assert main(["ui"]) == ExitCode.VALIDATION_ERROR


# --- Pliki dla przeglądarki ------------------------------------------------------------------


def test_thumbnail_keeps_proportions(tmp_path: Path) -> None:
    path = tmp_path / "page.png"
    Image.new("L", (300, 400), 255).save(path)
    with Image.open(io.BytesIO(thumbnail(path, 100))) as image:
        assert (image.format, image.size) == ("PNG", (75, 100))
    with Image.open(io.BytesIO(thumbnail(path, 1000))) as image:
        assert image.size == (300, 400)  # nie powiększa


def test_inline_images_only_from_the_book(tmp_path: Path) -> None:
    book = tmp_path / "książka"
    (book / "aplus").mkdir(parents=True)
    (book / "aplus" / "a&b.png").write_bytes(make_png(4, 4))
    (book / "manifest.json").write_text("{}", encoding="utf-8")
    (tmp_path / "obcy.png").write_bytes(make_png(4, 4))
    kept = "".join(
        f'<img src="{src}" alt="x">'
        for src in ("../obcy.png", "aplus/brak.png", "manifest.json", "https://example.com/a.png")
    )

    page = inline_images(f'<img src="aplus/a&amp;b.png" alt="Okładka">{kept}', book)

    assert page.startswith('<img src="data:image/png;base64,')
    assert page.endswith(f'" alt="Okładka">{kept}')
