# NFR-14: Scenariusze użycia w Gherkinie 🟡

Przypadki użycia KDP Studio zapisane jako scenariusze Gherkin (`*.feature`, po polsku) i uruchamiane przez `pytest-bdd` na kilku interfejsach: CLI i usługi (D11) dziś, przeglądarkowy UI z FR-25 ([`../ui.md`](../ui.md)) od etapu UI-3. Ten sam scenariusz przechodzi przez każdy interfejs, który go obsługuje, więc UI nie może rozjechać się z CLI (zasada 1 z FR-25: UI robi tylko to, co umie CLI). Ustalone 29.11.2026.

Ten dokument jest częścią specyfikacji z `requirements.md` (§11, NFR-14) i obowiązują w nim te same identyfikatory.

## Zasady

1. **Przypadki użycia, nie szczegóły.** 10–15 głównych ścieżek użytkownika (nowa książka, ponowne generowanie, limit kosztu, odrzucenie przez QA, chroniona nazwa w temacie, okładka, A+, cena). Szczegóły zachowania zostają w zwykłych testach pytest (NFR-03); scenariusz ich nie powtarza.
2. **Po polsku**, jak specyfikacja: każdy plik zaczyna się od `# language: pl` (słowa kluczowe Gherkina: `Funkcja`, `Scenariusz`, `Zakładając`, `Kiedy`, `Wtedy`, `Oraz`, `Ale`).
3. **Specyfikacja i test w jednym.** Pliki `*.feature` leżą w `docs/scenariusze/` i są częścią dokumentacji; każdy scenariusz ma tag z identyfikatorem wymagania (`@FR-17`), a zmiana zachowania zaczyna się od zmiany scenariusza. Scenariusz wymagania, którego jeszcze nie ma w programie, dostaje tag `@planowane` (niżej).
4. **Bez płatnych wywołań.** Scenariusze używają tylko fałszywych dostawców (`providers/fake.py`), także w UI: proces CLI uruchamiany przez UI dostaje katalog konfiguracji testów (`KDP_STUDIO_CONFIG_DIR`) z dostawcami `fake` z rejestru (`providers/registry.py`) i przygotowanymi odpowiedziami z pliku.
5. **Kroki opisują zamiar, nie kliknięcia.** „Kiedy generuję ponownie stronę 7”, a nie „Kiedy klikam przycisk w trzecim wierszu”. Jak to zrobić, wie sterownik.

## Sterowniki

Jeden zestaw kroków (`tests/scenariusze/steps/`) woła interfejs `Driver` (np. `new_book()`, `redo_pages()`, `book_state()`), a sterownik wybiera tag scenariusza i parametr testu:

| Tag | Sterownik | Jak działa | Kiedy biegnie |
|---|---|---|---|
| `@cli` | CLI | `cli.main([...])` w procesie, fałszywi dostawcy jak w `tests/test_cli.py` | zawsze, w `uv run pytest` i w CI na wszystkich systemach |
| `@uslugi` | Usługi (D11) | woła funkcje z `services/` bez CLI i konsoli; akcje bez usługi (nowa książka, ponowne generowanie) robi na razie sterownik CLI | zawsze, razem z `@cli` |
| `@ui` | Selenium | `kdp-studio ui` na wolnym porcie `127.0.0.1`, przeglądarka bez okna (Chrome headless), kroki przez stronę | osobno: `uv run pytest -m ui` i osobne zadanie CI na Linuksie |

- Scenariusz z kilkoma tagami przechodzi przez każdy z tych sterowników. `@uslugi` dostaje scenariusz, w którym krok „Kiedy” albo sprawdzana akcja ma już usługę; kolejna usługa to nadpisana metoda w `service_driver.py` i tag w scenariuszach, które obejmuje. Domyślne uruchomienie pomija sterownik UI (`-m "not ui"` w `pyproject.toml`), więc lokalne `uv run pytest` nie potrzebuje przeglądarki.
- Tagi `@cli`, `@uslugi` i `@ui` nie są znacznikami całego testu. `pytest-bdd` domyślnie tak je zamienia, ale wtedy scenariusz z `@cli` i `@ui` zniknąłby z domyślnego uruchomienia także dla CLI. Wtyczka `tests/scenariusze/tags.py` daje więc testowi parametr `driver_name` z jedną wartością na interfejs (`…[cli]`, `…[uslugi]`, `…[ui]`) i dopiero ta wartość ma znacznik `cli`, `uslugi` albo `ui`.
- Tagi wymagań są zwykłymi znacznikami: `uv run pytest -m "FR-17 and not ui"` (własne `-m` zastępuje domyślne, stąd `and not ui`). Tag spoza listy (`@cli`, `@uslugi`, `@ui`, `@planowane`, wymagania z tabel w §0 `requirements.md`) to błąd.
- `@planowane`: scenariusz musi się nie udać na sprawdzeniu w kroku (`xfail(strict=True, raises=AssertionError)`). Brak kroku albo wyjątek programu to nadal błąd. Gdy wymaganie zostanie wdrożone, test przestaje przechodzić, dopóki tag nie zniknie ze scenariusza.
- Krok „Wtedy wynik to „…”” używa słów, którymi UI pokaże kody wyjścia z §9.3 (`docs/ui.md`): „gotowe” (0), „błąd danych” (1), „częściowo” (2), „przekroczony limit kosztu” (3), „błąd dostawcy” (4).
- Strony wstępne (FR-23) są w scenariuszach włączone tak jak w programie, więc liczby stron zgadzają się z prawdziwą książką. Strony mają 30 DPI zamiast 300, żeby scenariusz trwał ułamek sekundy.
- **Selenium:** sterowniki przeglądarki pobiera Selenium Manager, bez ręcznej instalacji. Elementy strony wskazujemy po kluczach widżetów: Streamlit dodaje klucz widżetu do HTML jako klasę z przedrostkiem `st-key-`, więc każdy widżet, którego dotyka scenariusz, ma stały `key=` (np. `key="redo-page_07"`). Nie używamy klas generowanych przez Streamlit (zmieniają się między wersjami) ani położenia na stronie.
- **AppTest** (`streamlit.testing.v1`) zostaje do szybkich testów pojedynczych stron UI w zgłoszeniach etapów FR-25; Selenium sprawdza całe ścieżki tak, jak widzi je użytkownik.
- Zależności `pytest-bdd` i `selenium` są w grupie `dev` (`pytest-bdd`) i w dodatku testów UI (`selenium`), żeby CI bez przeglądarki ich nie potrzebowało (NFR-11).

## Przykład

[`ponowne-generowanie.feature`](ponowne-generowanie.feature):

```gherkin
# language: pl
@FR-17 @FR-10 @cli @uslugi
Funkcja: Ponowne generowanie wybranych stron
  Nieudaną stronę można narysować od nowa bez płacenia za całą książkę.

  Scenariusz: Generuję od nowa jedną stronę, reszta zostaje
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy generuję ponownie stronę 7
    Oraz składam książkę
    Wtedy wynik to „gotowe”
    Oraz wszystkie 24 strony są gotowe
    Oraz strona 7 ma nową grafikę
    Oraz pozostałe strony są bez zmian
    Oraz koszt książki wzrósł o koszt jednej grafiki
```

## Pliki

| Plik | Zawartość |
|---|---|
| `docs/scenariusze/*.feature` | Scenariusze |
| `tests/scenariusze/test_scenariusze.py` | Uruchamia każdy plik `.feature` z `docs/scenariusze/`, więc nowego pliku nie trzeba nigdzie dopisywać |
| `tests/scenariusze/steps/` | Kroki; nowy moduł trzeba dopisać do `pytest_plugins` w `tests/conftest.py` |
| `tests/scenariusze/driver.py` | Interfejs `Driver` i stan książki, który widzą kroki |
| `tests/scenariusze/cli_driver.py` | Sterownik CLI i fałszywe grafiki, z których każda jest inna |
| `tests/scenariusze/service_driver.py` | Sterownik usług (D11) i port `Progress`, który zapamiętuje komunikaty |
| `tests/scenariusze/tags.py` | Wybór sterownika, tagi wymagań i `@planowane` |
| `tests/scenariusze/test_tagi.py` | Testy tagów i reguł plików `.feature` (`# language: pl`, tag interfejsu i wymagania przy funkcji) |

## Scenariusze

| Plik | Przypadek użycia | Wymagania |
|---|---|---|
| [`nowa-ksiazka.feature`](nowa-ksiazka.feature) | Od tematu do `interior.pdf` | FR-17, FR-22, FR-23 |
| [`ponowne-generowanie.feature`](ponowne-generowanie.feature) | Jedna strona od nowa, reszta bez zmian. Do `images --redo` (#89) sterownik CLI ustawia `action: regenerate` w manifeście | FR-17, FR-10 |
| [`limit-kosztu.feature`](limit-kosztu.feature) | Przekroczony limit: kod 3 i stan w manifeście | FR-10 |
| [`chroniona-nazwa.feature`](chroniona-nazwa.feature) | Chroniona nazwa z `--strict`: kod 1 bez wywołań API. `@planowane` do FR-21 (#52) | FR-21 |
| [`wlasne-sceny.feature`](wlasne-sceny.feature) | Książka z własnych scen: po jednej na stronę, w kolejności z pliku | FR-26, FR-17 |
| [`bohaterowie.feature`](bohaterowie.feature) | Książka z bohaterem: w opisie każdej grafiki jest jego wygląd, a w żadnym nie ma imienia | FR-27, FR-04 |
| [`cena.feature`](cena.feature) | Koszt druku i cena minimalna gotowej książki | FR-16 |

## Etapy

| Etap | Zakres | Zgłoszenie |
|---|---|---|
| 1 ✅ | `pytest-bdd`, katalogi, interfejs `Driver`, sterownik CLI i pierwsze 3–5 scenariuszy | #99 |
| 1a ✅ | Sterownik usług (`@uslugi`): cena i składanie książki przez `services/` (D11) | #105 |
| 2 ⬜ | Sterownik Selenium (po UI-3, #88): uruchamianie UI w teście, fałszywi dostawcy w procesie CLI, zadanie CI | #100 |
| dalej | Każdy etap FR-25 od UI-3 dopisuje tag `@ui` i kroki sterownika dla scenariuszy, które obejmuje | zgłoszenia etapów |
