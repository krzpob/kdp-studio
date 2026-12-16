# NFR-14: Scenariusze użycia w Gherkinie 🟡

Przypadki użycia KDP Studio zapisane jako scenariusze Gherkin (`*.feature`, po polsku) i uruchamiane przez `pytest-bdd` na kilku interfejsach: CLI, usługi (D11) i przeglądarkowy UI z FR-25 ([`../ui.md`](../ui.md)). Ten sam scenariusz przechodzi przez każdy interfejs, który go obsługuje, więc UI nie może rozjechać się z CLI (zasada 1 z FR-25: UI robi tylko to, co umie CLI). Ustalone 29.11.2026.

Ten dokument jest częścią specyfikacji z `requirements.md` (§11, NFR-14) i obowiązują w nim te same identyfikatory.

## Zasady

1. **Przypadki użycia, nie szczegóły.** 10–15 głównych ścieżek użytkownika (nowa książka, ponowne generowanie, limit kosztu, odrzucenie przez QA, chroniona nazwa w temacie, okładka, A+, cena). Szczegóły zachowania zostają w zwykłych testach pytest (NFR-03); scenariusz ich nie powtarza.
2. **Po polsku**, jak specyfikacja: każdy plik zaczyna się od `# language: pl` (słowa kluczowe Gherkina: `Funkcja`, `Scenariusz`, `Zakładając`, `Kiedy`, `Wtedy`, `Oraz`, `Ale`).
3. **Specyfikacja i test w jednym.** Pliki `*.feature` leżą w `docs/scenariusze/` i są częścią dokumentacji; każdy scenariusz ma tag z identyfikatorem wymagania (`@FR-17`), a zmiana zachowania zaczyna się od zmiany scenariusza. Scenariusz wymagania, którego jeszcze nie ma w programie, dostaje tag `@planowane` (niżej).
4. **Bez płatnych wywołań.** Scenariusze używają tylko fałszywych dostawców (`providers/fake.py`), także w UI: UI i procesy kroków dostają katalog konfiguracji testów (`KDP_STUDIO_CONFIG_DIR`) z dostawcami `fake` z rejestru (`providers/registry.py`) i przygotowanymi odpowiedziami z pliku (niżej, „Fałszywi dostawcy”).
5. **Kroki opisują zamiar, nie kliknięcia.** „Kiedy generuję ponownie stronę 7”, a nie „Kiedy klikam przycisk w trzecim wierszu”. Jak to zrobić, wie sterownik.

## Sterowniki

Jeden zestaw kroków (`tests/scenariusze/steps/`) woła interfejs `Driver` (np. `new_book()`, `redo_pages()`, `book_state()`), a sterownik wybiera tag scenariusza i parametr testu:

| Tag | Sterownik | Jak działa | Kiedy biegnie |
|---|---|---|---|
| `@cli` | CLI | `cli.main([...])` w procesie, fałszywi dostawcy jak w `tests/test_cli.py` | zawsze, w `uv run pytest` i w CI na wszystkich systemach |
| `@uslugi` | Usługi (D11) | woła funkcje z `services/` bez CLI i konsoli; nowa książka to krok pomysłów i kolejne kroki kreatora (`wizard_steps()`, FR-25 UI-6), jak w UI; akcje bez usługi (książka z własnych scen albo z bohaterem) robi na razie sterownik CLI | zawsze, razem z `@cli` |
| `@ui` | Selenium | `kdp-studio ui` na wolnym porcie `127.0.0.1`, przeglądarka bez okna (Chrome headless), kroki przez stronę | osobno: `uv run --extra ui --group ui-test pytest -m ui` (potrzebny Chrome) i osobne zadanie CI na Linuksie |

- Scenariusz z kilkoma tagami przechodzi przez każdy z tych sterowników. `@uslugi` dostaje scenariusz, w którym krok „Kiedy” albo sprawdzana akcja ma już usługę; kolejna usługa to nadpisana metoda w `service_driver.py` i tag w scenariuszach, które obejmuje. Domyślne uruchomienie pomija sterownik UI (`-m "not ui"` w `pyproject.toml`), więc lokalne `uv run pytest` nie potrzebuje przeglądarki.
- Tagi `@cli`, `@uslugi` i `@ui` nie są znacznikami całego testu. `pytest-bdd` domyślnie tak je zamienia, ale wtedy scenariusz z `@cli` i `@ui` zniknąłby z domyślnego uruchomienia także dla CLI. Wtyczka `tests/scenariusze/tags.py` daje więc testowi parametr `driver_name` z jedną wartością na interfejs (`…[cli]`, `…[uslugi]`, `…[ui]`) i dopiero ta wartość ma znacznik `cli`, `uslugi` albo `ui`.
- Tagi wymagań są zwykłymi znacznikami: `uv run pytest -m "FR-17 and not ui"` (własne `-m` zastępuje domyślne, stąd `and not ui`). Tag spoza listy (`@cli`, `@uslugi`, `@ui`, `@planowane`, wymagania z tabel w §0 `requirements.md`) to błąd.
- `@planowane`: scenariusz musi się nie udać na sprawdzeniu w kroku (`xfail(strict=True, raises=AssertionError)`). Brak kroku albo wyjątek programu to nadal błąd. Gdy wymaganie zostanie wdrożone, test przestaje przechodzić, dopóki tag nie zniknie ze scenariusza.
- Krok „Wtedy wynik to „…”” używa słów, którymi UI pokaże kody wyjścia z §9.3 (`docs/ui.md`): „gotowe” (0), „błąd danych” (1), „częściowo” (2), „przekroczony limit kosztu” (3), „błąd dostawcy” (4).
- Strony wstępne (FR-23) są w scenariuszach włączone tak jak w programie, więc liczby stron zgadzają się z prawdziwą książką. Strony mają 30 DPI zamiast 300, żeby scenariusz trwał ułamek sekundy.
- **Selenium:** sterowniki przeglądarki pobiera Selenium Manager, bez ręcznej instalacji. Elementy strony wskazujemy po kluczach widżetów: Streamlit dodaje klucz widżetu do HTML jako klasę z przedrostkiem `st-key-`, więc każdy widżet, którego dotyka scenariusz, ma stały `key=` (np. `key="redo-page_07"`). Nie używamy klas generowanych przez Streamlit (zmieniają się między wersjami) ani położenia na stronie.
- **AppTest** (`streamlit.testing.v1`) zostaje do szybkich testów pojedynczych stron UI w zgłoszeniach etapów FR-25; Selenium sprawdza całe ścieżki tak, jak widzi je użytkownik.
- Zależności: `pytest-bdd` jest w grupie `dev`, a `selenium` w osobnej grupie `ui-test`, więc testy bez przeglądarki go nie potrzebują (NFR-11). To grupa, a nie dodatek jak `ui`, bo Selenium służy tylko testom. Instalują ją zadanie ze scenariuszami `@ui` i mypy, które sprawdza też sterownik.

## Sterownik UI

- **Uruchomienie** (`ui_server.py`): każdy scenariusz ma własne `kdp-studio ui` w `tmp_path`, z prawdziwym poleceniem i procesem kroku. Port i tryb bez otwierania przeglądarki ustawiają zmienne Streamlita. Test czeka, aż Streamlit zgłosi gotowość, a na końcu zamyka całą grupę procesów. Chrome jest jeden na całe uruchomienie testów.
- **Prawdziwy klucz nie trafi do testu.** `kdp-studio ui` wczytuje `.env`, dlatego `OPENAI_API_KEY` i ścieżka własnego profilu ICC są w jego środowisku ustawione na puste. Ustawionych zmiennych, nawet pustych, `.env` nie nadpisuje.
- **Akcje** (`ui_driver.py`): składanie i cena zaczynają się od listy książek, a każda akcja to nowa sesja przeglądarki. Nową książkę (także z bohaterem albo z własnymi scenami, UI-10) zakłada formularz i kreator, tryb ścisły na razie sterownik CLI, a stan książki sterownik czyta z jej plików. Nowa akcja w UI to nadpisana metoda i tag `@ui` w scenariuszach, które obejmuje.
- **Wynik kroku** sterownik czyta ze słów na stronie i zamienia na kod z §9.3 według `EXIT_CODES`. „Zatrzymane”, „awaria” albo brak elementu na stronie to `RuntimeError`, więc `@planowane` takiego błędu nie ukryje.
- **Wybór elementów:** klucz widżetu i rola ARIA (`tab`, `option`, `combobox`). `st.page_link` nie ma `key=`, więc pozycję listy książek wskazuje klucz jej ramki. Sterownik czeka na stan strony, bez stałych pauz.
- **Po nieudanym scenariuszu** w `ui-artifacts/` (poza repozytorium) zostaje log UI i zrzut strony, a gdy UI nie ruszy, sam log. W CI to artefakt `scenariusze-ui`.
- Selenium Manager szuka chromedrivera pasującego do zainstalowanego Chrome i w razie potrzeby go pobiera. Statystyki użycia są wyłączone (`SE_AVOID_STATS`).

## Fałszywi dostawcy

| Sterownik | Dostawcy |
|---|---|
| `@cli`, `@uslugi` | W pamięci, podmienieni w procesie testu (`MemoryFakes`) |
| `@ui` | `fake` z rejestru, ten sam w teście, w UI i w procesie kroku (`FileFakes`, `providers/fake_file.py`) |

- Dostawca `fake` działa tylko z `providers.fake_responses` w `settings.yaml`. Domyślna konfiguracja tego klucza nie ma, co sprawdza test, więc samo `--image-provider fake` to błąd konfiguracji. Komunikaty o dostępnych dostawcach go nie podają.
- Plik JSON ma odpowiedzi `text` i `vision` według nazwy klasy schematu oraz listę `images` z kolejnymi grafikami PNG. Brak odpowiedzi albo grafiki to błąd dostawcy.
- Każde wywołanie dopisuje wiersz do pliku `<odpowiedzi>.calls`. Dzięki temu test liczy wywołania ze wszystkich procesów, a grafiki się nie powtarzają. Grafiki może naraz generować tylko jeden proces, ale w wielu wątkach.

## Przykład

[`ponowne-generowanie.feature`](ponowne-generowanie.feature):

```gherkin
# language: pl
@FR-17 @FR-10 @cli
Funkcja: Ponowne generowanie wybranych stron
  Nieudaną stronę można narysować od nowa bez płacenia za całą książkę.

  @uslugi @ui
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
| `tests/scenariusze/cli_driver.py` | Sterownik CLI |
| `tests/scenariusze/fakes.py` | Fałszywi dostawcy w pamięci i w pliku oraz grafiki, z których każda jest inna |
| `tests/scenariusze/service_driver.py` | Sterownik usług (D11) i port `Progress`, który zapamiętuje komunikaty |
| `tests/scenariusze/ui_driver.py` | Sterownik UI (Selenium) |
| `tests/scenariusze/ui_server.py` | Uruchamianie i zamykanie `kdp-studio ui`; testy w `test_ui_server.py`, bez przeglądarki |
| `tests/scenariusze/tags.py` | Wybór sterownika, tagi wymagań i `@planowane` |
| `tests/scenariusze/test_tagi.py` | Testy tagów i reguł plików `.feature` (`# language: pl`, tag interfejsu i wymagania przy funkcji) |

## Scenariusze

| Plik | Przypadek użycia | Wymagania |
|---|---|---|
| [`nowa-ksiazka.feature`](nowa-ksiazka.feature) | Od tematu do `interior.pdf`: w CLI `generate`, w usługach i UI kreator krok po kroku (formularz, plan, potwierdzenie, „Dalej”) | FR-17, FR-22, FR-23, FR-25 |
| [`ponowne-generowanie.feature`](ponowne-generowanie.feature) | Jedna strona od nowa (`images --redo`), reszta bez zmian. Nieznana strona: kod 1 bez wywołań API i bez zmian w książce (tylko `@cli`, bo w UI strony wybiera się z galerii) | FR-17, FR-10 |
| [`limit-kosztu.feature`](limit-kosztu.feature) | Przekroczony limit: kod 3 i stan w manifeście; w UI limit z formularza zatrzymuje krok grafik | FR-10, FR-25 |
| [`chroniona-nazwa.feature`](chroniona-nazwa.feature) | Chroniona nazwa z `--strict`: kod 1 bez wywołań API | FR-21 |
| [`wlasne-sceny.feature`](wlasne-sceny.feature) | Książka z własnych scen: po jednej na stronę, w kolejności z pliku (UI: przełącznik „Mam własne sceny” i wgrany plik scen) | FR-26, FR-17, FR-25 |
| [`bohaterowie.feature`](bohaterowie.feature) | Książka z bohaterem: w opisie każdej grafiki jest jego wygląd, a w żadnym nie ma imienia (UI: wygląd i imię wpisane w sekcji „Bohaterowie”) | FR-27, FR-04, FR-25 |
| [`poprawki-pomyslow.feature`](poprawki-pomyslow.feature) | Plan wymiany pomysłu z kosztem bez zmian w książce, nowy pomysł strony z nową grafiką (`ideas --redo`, potem `images --redo`) i poprawiony tytuł w opisie KDP bez kosztów (CLI: ręczna edycja `ideas.json` i `finalize`; usługi i UI: `save_ideas()`) | FR-17, FR-03 |
| [`okladka-i-aplus.feature`](okladka-i-aplus.feature) | Okładka bez koloru z wybraną stroną na przodzie (bez kosztu) i poprawiony nagłówek A+, który zostaje, gdy A+ powstaje jeszcze raz (CLI: ręczna edycja `aplus/texts.yaml`; usługi i UI: `save_aplus_texts()`). A+ w układzie trzech banerów z napisami, który zostaje przy ponowieniu bez wyboru układu i nie płaci drugi raz (#131) | FR-15, FR-24, FR-25 |
| [`cena.feature`](cena.feature) | Koszt druku i cena minimalna gotowej książki oraz zapis sprawdzonej ceny w książce, która jej nie miała (tylko CLI i usługi, bo karta „Cena” nic nie zapisuje) | FR-16 |
| [`opublikowana-ksiazka.feature`](opublikowana-ksiazka.feature) | Oznaczenie gotowej książki ASIN-em (CLI `published`, UI przycisk „Opublikowano”), odmowa nowej okładki bez potwierdzenia (CLI i usługi: kod 1; UI: nieaktywny przycisk planu bez „Zmieniam mimo publikacji”), okładka z potwierdzeniem i nowe słowa kluczowe bez blokady | FR-28, FR-25 |
| [`dodawanie-stron.feature`](dodawanie-stron.feature) | Nowe strony na końcu gotowej książki: z zapasu pomysłów bez wywołań API, brakujące pomysły od modelu i potem zwykłe grafiki i składanie (`continue_book()`: CLI `images` i `finalize`, usługi i UI kreator). Odmowa dla opublikowanej książki i przy przejściu przez 100 grafik (CLI i usługi: kod 1; UI: nie ma ramki albo pole nie przyjmie tylu stron) | FR-32, FR-25 |
| [`kopia-na-rynek.feature`](kopia-na-rynek.feature) | Niemiecka kopia gotowej książki z okładką i A+: te same strony, nowy tytuł, przetłumaczone teksty, jedno wywołanie modelu, oryginał bez zmian. Rynek z tym samym językiem odrzucony (CLI i usługi: kod 1; UI: nie ma go na liście) | FR-29, FR-25 |

## Etapy

| Etap | Zakres | Zgłoszenie |
|---|---|---|
| 1 ✅ | `pytest-bdd`, katalogi, interfejs `Driver`, sterownik CLI i pierwsze 3–5 scenariuszy | #99 |
| 1a ✅ | Sterownik usług (`@uslugi`): cena i składanie książki przez `services/` (D11) | #105 |
| 2 ✅ | Sterownik Selenium (po UI-3, #88): uruchamianie UI w teście, dostawca `fake` z pliku, zadanie CI, pierwsze scenariusze `@ui` (składanie po ponownym generowaniu i cena) | #100 |
| dalej | Każdy następny etap FR-25 dopisuje tag `@ui` i kroki sterownika dla scenariuszy, które obejmuje | zgłoszenia etapów |
