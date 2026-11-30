"""Skrypt Streamlita, który uruchamia `kdp-studio ui` (FR-25): lista stron aplikacji."""

from __future__ import annotations

import sys

import streamlit as st

from kdp_studio.ui.book_page import book_page
from kdp_studio.ui.launch import UiArgs


def main() -> None:
    st.set_page_config(page_title="KDP Studio", page_icon="🖍️", layout="wide")
    args = UiArgs.from_argv(sys.argv[1:])

    def book() -> None:
        book_page(args)

    # Jedyna strona jest domyślna, więc ma adres `/?book=…`. `url_path` zadziała dopiero obok
    # innej strony startowej: lista książek (UI-1) będzie linkować do `/ksiazka?book=…`.
    st.navigation([st.Page(book, title="Książka", url_path="ksiazka")]).run()


if __name__ == "__main__":
    main()
