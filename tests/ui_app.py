"""Otwieranie stron UI w `AppTest` jak w przeglądarce. Importuj po `importorskip("streamlit")`."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest
from streamlit.testing.v1.element_tree import PageLink
from streamlit.util import calc_hash

from kdp_studio.ui.launch import APP, UiArgs

BOOK_URL = "ksiazka"


def start_ui(monkeypatch: pytest.MonkeyPatch, start: str | None = None) -> AppTest:
    """Nowe uruchomienie UI z listą z `output/`; `start` to `kdp-studio ui <książka>`.

    Sama aplikacja, bez pierwszego `run()`: test może jeszcze zmienić adres i stan sesji.
    """
    args = UiArgs(Path("output").resolve(), start)
    monkeypatch.setattr(sys, "argv", [str(APP), *args.to_argv()])
    st.cache_resource.clear()  # stan procesu UI
    return new_session()


def new_session() -> AppTest:
    """Kolejna karta albo odświeżenie strony w tym samym uruchomieniu UI."""
    return AppTest.from_file(str(APP), default_timeout=30)


def go_to(app: AppTest, url_path: str) -> AppTest:
    """Ustawia adres strony. `AppTest.switch_page()` umie tylko strony z osobnych plików."""
    app._page_hash = calc_hash(url_path)
    return app


def links(app: AppTest) -> dict[str, PageLink]:
    """Linki `st.page_link` na stronie według tekstu, bez Markdownu."""
    found = [link for link in app.get("page_link") if isinstance(link, PageLink)]
    return {unescaped(link.proto.label).strip("*"): link for link in found}


def click(app: AppTest, label: str) -> AppTest:
    """Klika link jak przeglądarka: otwiera jego stronę z parametrami tylko z linku."""
    link = links(app)[label].proto
    app._page_hash = link.page_script_hash
    app.query_params.clear()
    for pair in filter(None, link.query_string.split("&")):
        key, value = pair.split("=")
        app.query_params[key] = value
    app.run()
    assert not app.exception
    return app


def unescaped(text: str) -> str:
    """Tekst bez ukośników z `plain()`."""
    return text.replace("\\", "")


def texts(app: AppTest) -> str:
    """Cały tekst strony."""
    elements = [*app.title, *app.markdown, *app.caption, *app.error, *app.warning, *app.info]
    return unescaped("\n".join(str(e.value) for e in elements))
