"""Granice warstw: pipeline i kontrakty bez SDK dostawców (NFR-02), usługi bez interfejsów (D11)."""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

import pytest

import kdp_studio

PACKAGE = Path(kdp_studio.__file__).parent
VENDOR_SDKS = {"openai", "google", "anthropic", "firefly"}
# Biblioteki interfejsów i moduły adapterów, które wołają usługi (nigdy odwrotnie).
INTERFACES = {"typer", "streamlit", "kdp_studio.cli", "kdp_studio.ui"}
PIPELINE = sorted((PACKAGE / "pipeline").glob("*.py"))
SERVICES = sorted((PACKAGE / "services").glob("*.py"))
UI = sorted((PACKAGE / "ui").glob("*.py"))
VENDOR_FREE = [
    *PIPELINE,
    *SERVICES,
    *UI,
    PACKAGE / "providers" / "base.py",
    PACKAGE / "providers" / "registry.py",
]


def _imports(path: Path) -> set[str]:
    """Importowane moduły razem z nadrzędnymi: `a.b` i `from a import b` dają `a` i `a.b`."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: import względny omija tę kontrolę"
            names |= {f"{node.module}.{alias.name}" for alias in node.names}
    parts = [name.split(".") for name in names]
    return {".".join(p[:end]) for p in parts for end in range(1, len(p) + 1)}


def _id(path: Path) -> str:
    return f"{path.parent.name}/{path.name}"


@pytest.mark.parametrize("path", VENDOR_FREE, ids=_id)
def test_no_vendor_sdk_imports(path: Path) -> None:
    assert not _imports(path) & VENDOR_SDKS


@pytest.mark.parametrize("path", SERVICES, ids=_id)
def test_services_do_not_import_interfaces(path: Path) -> None:
    assert not _imports(path) & INTERFACES


@pytest.mark.parametrize("path", PIPELINE, ids=_id)
def test_pipeline_does_not_import_services_or_interfaces(path: Path) -> None:
    assert not _imports(path) & (INTERFACES | {"kdp_studio.services"})


@pytest.mark.parametrize("path", UI, ids=_id)
def test_ui_does_not_import_the_cli(path: Path) -> None:
    """UI woła usługi, nie polecenia CLI (FR-25, zasada 1)."""
    assert not _imports(path) & {"typer", "kdp_studio.cli"}


def test_services_load_without_interfaces() -> None:
    """Także pośrednio, np. przez wspólny moduł, który zacząłby importować typer."""
    modules = ", ".join(f"kdp_studio.services.{path.stem}" for path in SERVICES)
    code = f"import sys, {modules}; print(sorted({INTERFACES!r} & set(sys.modules)))"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
