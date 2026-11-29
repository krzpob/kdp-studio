"""Wszystkie scenariusze z docs/scenariusze/ (NFR-14); nowy plik .feature dochodzi sam."""

from __future__ import annotations

from pytest_bdd import scenarios

from tests.scenariusze.tags import FEATURES_DIR

scenarios(str(FEATURES_DIR))
