"""NFR-14: dostawca `fake` z odpowiedziami z pliku, używany w innych procesach niż test."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pydantic import BaseModel

from kdp_studio.cli import ExitCode, main
from kdp_studio.config import AppConfig, ConfigError
from kdp_studio.providers.base import ImageRequest, ProviderError
from kdp_studio.providers.fake import make_png
from kdp_studio.providers.fake_file import calls_path
from kdp_studio.providers.registry import (
    create_image_provider,
    create_text_provider,
    create_vision_provider,
)
from tests.conftest import ConfigDirFactory, fake_settings

REQUEST = ImageRequest(prompt="Scene: a cat.", aspect="1:1", quality="low")


class Answer(BaseModel):
    text: str


class Other(BaseModel):
    text: str


@pytest.fixture
def responses(
    tmp_path: Path, config_dir: ConfigDirFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Plik z odpowiedziami w katalogu konfiguracji, wskazany ścieżką względną."""
    providers = {"fake_responses": "odpowiedzi.json"}
    directory = config_dir(settings=fake_settings(providers=providers))
    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(directory))
    names = [f"{number}.png" for number in range(1, 5)]
    for number, name in enumerate(names, start=1):
        (directory / name).write_bytes(make_png(10 + number, 20))
    data = {"Answer": {"text": "odpowiedź"}}
    path = directory / "odpowiedzi.json"
    path.write_text(json.dumps({"text": data, "vision": data, "images": names}), encoding="utf-8")
    return path


def test_default_config_never_uses_the_fake(repo_config: AppConfig) -> None:
    providers = repo_config.settings.providers
    assert "fake" not in (providers.text, providers.image, providers.vision)
    assert providers.fake_responses is None


@pytest.mark.parametrize(
    "create", [create_text_provider, create_image_provider, create_vision_provider]
)
def test_fake_needs_a_file_and_is_not_suggested(
    create: object, config_dir: ConfigDirFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert callable(create)
    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(config_dir()))
    with pytest.raises(ConfigError, match="tylko do testów"):
        create("fake", "fake-model")
    with pytest.raises(ConfigError, match=r"Dostępni: openai$"):
        create("gemini", "x")


def test_image_provider_flag_cannot_turn_the_fake_on(
    config_dir: ConfigDirFactory,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("KDP_STUDIO_CONFIG_DIR", str(config_dir()))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    monkeypatch.chdir(tmp_path)
    args = ["generate", "--theme", "Koty", "--age", "przedszkole", "--style", "kawaii"]
    args += ["--copyright-owner", "Test", "--image-provider", "fake"]
    assert main(args) == ExitCode.VALIDATION_ERROR
    assert "tylko do testów" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, "{", '{"nieznane": 1}'])
def test_bad_file_is_a_config_error(content: str | None, responses: Path) -> None:
    if content is None:
        responses.unlink()
    else:
        responses.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError, match=r"odpowiedzi\.json"):
        create_text_provider("fake", "fake-text")


def test_answers_come_from_the_file_by_schema(responses: Path) -> None:
    text = create_text_provider("fake", "fake-text")
    vision = create_vision_provider("fake", "fake-vision")
    assert text.complete_json("s", "u", Answer)[0] == Answer(text="odpowiedź")
    assert vision.assess(b"", "i", Answer)[0] == Answer(text="odpowiedź")
    with pytest.raises(ProviderError, match="brak odpowiedzi text Other"):
        text.complete_json("s", "u", Other)
    assert calls_path(responses).read_text(encoding="utf-8").split() == [
        '"text"',
        '"vision"',
        '"text"',
    ]


def test_threads_get_different_images(responses: Path) -> None:
    provider = create_image_provider("fake", "fake-image")
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: provider.generate(REQUEST), range(4)))
    assert sorted(result.width for result in results) == [11, 12, 13, 14]
    with pytest.raises(ProviderError, match="jest 4, brak 5"):
        provider.generate(REQUEST)


def test_another_process_continues_the_sequence(responses: Path) -> None:
    assert create_image_provider("fake", "fake-image").generate(REQUEST).width == 11
    code = (
        "from kdp_studio.providers.base import ImageRequest\n"
        "from kdp_studio.providers.registry import create_image_provider\n"
        "request = ImageRequest(prompt='x', aspect='1:1', quality='low')\n"
        "print(create_image_provider('fake', 'fake-image').generate(request).width)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=os.environ
    )
    assert result.stdout.strip() == "12"
    assert create_image_provider("fake", "fake-image").generate(REQUEST).width == 13
