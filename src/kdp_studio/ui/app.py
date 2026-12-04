"""Skrypt Streamlita, który uruchamia `kdp-studio ui` (FR-25): lista stron aplikacji."""

from __future__ import annotations

import sys

import streamlit as st

from kdp_studio.ui.book_page import book_page
from kdp_studio.ui.books_page import books_page
from kdp_studio.ui.launch import UiArgs
from kdp_studio.ui.new_book_page import new_book_page


def main() -> None:
    st.set_page_config(page_title="KDP Studio", page_icon="🖍️", layout="wide")
    args = UiArgs.from_argv(sys.argv[1:])

    def books() -> None:
        books_page(args, book_link, new_link)

    def book() -> None:
        book_page(args, books_link)

    def new() -> None:
        new_book_page(args, book_link, books_link)

    books_link = st.Page(books, title="Książki", icon=":material/library_books:", default=True)
    book_link = st.Page(
        book, title="Podgląd książki", icon=":material/menu_book:", url_path="ksiazka"
    )
    new_link = st.Page(new, title="Nowa książka", icon=":material/add_circle:", url_path="nowa")
    st.navigation([books_link, book_link, new_link]).run()


if __name__ == "__main__":
    main()
