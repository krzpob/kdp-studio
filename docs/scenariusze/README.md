# NFR-14: Scenariusze użycia w Gherkinie ⬜

Przypadki użycia KDP Studio zapisane jako scenariusze Gherkin (`*.feature`, po polsku) i uruchamiane przez `pytest-bdd` na kilku interfejsach: CLI dziś, przeglądarkowy UI z FR-25 ([`../ui.md`](../ui.md)) od etapu UI-3. Ten sam scenariusz przechodzi przez każdy interfejs, który go obsługuje, więc UI nie może rozjechać się z CLI (zasada 1 z FR-25: UI robi tylko to, co umie CLI). Ustalone 29.11.2026.

Ten dokument jest częścią specyfikacji z `requirements.md` (§11, NFR-14) i obowiązują w nim te same identyfikatory.

## Zasady

1. **Przypadki użycia, nie szczegóły.** 10–15 głównych ścieżek użytkownika (nowa książka, ponowne generowanie, limit kosztu, odrzucenie przez QA, chroniona nazwa w temacie, okładka, A+, cena). Szczegóły zachowania zostają w zwykłych testach pytest (NFR-03); scenariusz ich nie powtarza.
2. **Po polsku**, jak specyfikacja: każdy plik zaczyna się od `# language: pl` (słowa kluczowe Gherkina: `Funkcja`, `Scenariusz`, `Zakładając`, `Kiedy`, `Wtedy`, `Oraz`, `Ale`).
3. **Specyfikacja i test w jednym.** Pliki `*.feature` leżą w `docs/scenariusze/` i są częścią dokumentacji; każdy scenariusz ma tag z identyfikatorem wymagania (`@FR-17`), a zmiana zachowania zaczyna się od zmiany scenariusza.
4. **Bez płatnych wywołań.** Scenariusze używają tylko fałszywych dostawców (`providers/fake.py`), także w UI: proces CLI uruchamiany przez UI dostaje katalog konfiguracji testów (`KDP_STUDIO_CONFIG_DIR`) z dostawcami `fake` z rejestru (`providers/registry.py`) i przygotowanymi odpowiedziami z pliku.
5. **Kroki opisują zamiar, nie kliknięcia.** „Kiedy generuję ponownie stronę 7”, a nie „Kiedy klikam przycisk w trzecim wierszu”. Jak to zrobić, wie sterownik.

## Sterowniki

Jeden zestaw kroków (`tests/scenariusze/steps/`) woła interfejs `Driver` (np. `new_book()`, `redo_pages()`, `book_state()`), a sterownik wybiera tag scenariusza i parametr testu:

| Tag | Sterownik | Jak działa | Kiedy biegnie |
|---|---|---|---|
| `@cli` | CLI | `cli.main([...])` w procesie, fałszywi dostawcy jak w `tests/test_cli.py` | zawsze, w `uv run pytest` i w CI na wszystkich systemach |
| `@ui` | Selenium | `kdp-studio ui` na wolnym porcie `127.0.0.1`, przeglądarka bez okna (Chrome headless), kroki przez stronę | osobno: `uv run pytest -m ui` i osobne zadanie CI na Linuksie |

- Scenariusz z oboma tagami przechodzi przez oba sterowniki; tagi `pytest-bdd` zamienia na znaczniki pytest, więc domyślne uruchomienie pomija `@ui` (`-m "not ui"` w ustawieniach), a lokalne `uv run pytest` nie potrzebuje przeglądarki.
- **Selenium:** sterowniki przeglądarki pobiera Selenium Manager, bez ręcznej instalacji. Elementy strony wskazujemy po kluczach widżetów: Streamlit dodaje klucz widżetu do HTML jako klasę z przedrostkiem `st-key-`, więc każdy widżet, którego dotyka scenariusz, ma stały `key=` (np. `key="redo-page_07"`). Nie używamy klas generowanych przez Streamlit (zmieniają się między wersjami) ani położenia na stronie.
- **AppTest** (`streamlit.testing.v1`) zostaje do szybkich testów pojedynczych stron UI w zgłoszeniach etapów FR-25; Selenium sprawdza całe ścieżki tak, jak widzi je użytkownik.
- Zależności `pytest-bdd` i `selenium` są w grupie `dev` (`pytest-bdd`) i w dodatku testów UI (`selenium`), żeby CI bez przeglądarki ich nie potrzebowało (NFR-11).

## Przykład

```gherkin
# language: pl
@FR-17 @cli @ui
Funkcja: Ponowne generowanie wybranych stron

  Scenariusz: Generuję od nowa jedną stronę, reszta zostaje
    Zakładając, że mam gotową książkę z 24 stronami
    Kiedy generuję ponownie stronę 7
    Wtedy strona 7 ma nową grafikę
    Oraz pozostałe strony są bez zmian
    Oraz koszt książki wzrósł o koszt jednej grafiki
```

## Etapy

| Etap | Zakres | Zgłoszenie |
|---|---|---|
| 1 | `pytest-bdd`, katalogi, interfejs `Driver`, sterownik CLI i pierwsze 3–5 scenariuszy | #99 |
| 2 | Sterownik Selenium (po UI-3, #88): uruchamianie UI w teście, fałszywi dostawcy w procesie CLI, zadanie CI | #100 |
| dalej | Każdy etap FR-25 od UI-3 dopisuje tag `@ui` i kroki sterownika dla scenariuszy, które obejmuje | zgłoszenia etapów |
