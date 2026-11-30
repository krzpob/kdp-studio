"""Tagi scenariuszy (NFR-14): wybór sterownika, wymagania i scenariusze przed wdrożeniem.

`@cli`, `@uslugi` i `@ui` nie stają się znacznikami całego testu: scenariusz z `@cli` i `@ui`
zniknąłby wtedy także z domyślnego `-m "not ui"`. Zamiast tego test dostaje parametr
`driver_name` po jednej wartości na interfejs i dopiero ta wartość ma znacznik, np. `cli`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
FEATURES_DIR = ROOT / "docs" / "scenariusze"
REQUIREMENTS = ROOT / "docs" / "requirements.md"

INTERFACES = ("cli", "uslugi", "ui")
PLANNED = "planowane"
_INTERFACE_MARK = "interfejs"
_STATUS_ROW = re.compile(r"^\| (N?FR-\d+[a-z]?) \|", re.MULTILINE)


def requirement_ids() -> set[str]:
    """Identyfikatory z tabel stanu w §0 wymagań."""
    return set(_STATUS_ROW.findall(REQUIREMENTS.read_text(encoding="utf-8")))


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "cli: scenariusz NFR-14 przez sterownik CLI")
    config.addinivalue_line("markers", "uslugi: scenariusz NFR-14 przez usługi (D11), bez CLI")
    config.addinivalue_line("markers", "ui: scenariusz NFR-14 przez przeglądarkę (Selenium)")
    config.addinivalue_line("markers", f"{_INTERFACE_MARK}(nazwa): interfejs z tagu scenariusza")
    for requirement in sorted(requirement_ids()):
        config.addinivalue_line("markers", f"{requirement}: scenariusz wymagania {requirement}")


@pytest.hookimpl(tryfirst=True)  # przed domyślną wersją z pytest-bdd, w każdej kolejności wtyczek
def pytest_bdd_apply_tag(tag: str, function: Callable[..., object]) -> bool:
    if tag in INTERFACES:
        pytest.mark.usefixtures("driver")(function)
        getattr(pytest.mark, _INTERFACE_MARK)(tag)(function)
    elif tag == PLANNED:
        # Tylko niespełnione kroki: brak kroku albo wyjątek programu to nadal błąd. strict:
        # po wdrożeniu wymagania test nie przejdzie, dopóki tag nie zniknie ze scenariusza.
        reason = f"@{PLANNED}: wymaganie jeszcze niewdrożone"
        pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)(function)
    elif tag in requirement_ids():
        getattr(pytest.mark, tag)(function)
    else:
        interfaces = ", ".join(f"@{name}" for name in INTERFACES)
        raise ValueError(
            f"nieznany tag @{tag}: dozwolone {interfaces}, @{PLANNED} i wymagania z §0"
        )
    return True


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    tags = {mark.args[0] for mark in metafunc.definition.iter_markers(_INTERFACE_MARK)}
    if tags:
        params = [
            pytest.param(name, marks=getattr(pytest.mark, name))
            for name in INTERFACES
            if name in tags
        ]
        metafunc.parametrize("driver_name", params)
