# FR-25: Interfejs graficzny (Streamlit) 🟡

Etap 4 roadmapy (`requirements.md`, §13): generowanie bez terminala. Zbiorcze zgłoszenie: #95.

Ten dokument jest częścią specyfikacji z `requirements.md` i obowiązują w nim te same identyfikatory (FR, NFR, D). W `requirements.md` zostaje tylko krótki wpis FR-25 z odnośnikiem tutaj i wiersz w §0.

## Cel i zakres

- Jedna osoba, na własnym komputerze, w przeglądarce: przegląd książek, podgląd plików, uruchamianie kroków, poprawki między krokami.
- Bez kont, bez wielu użytkowników, bez pracy na serwerze. Produkt dla innych to osobna decyzja (roadmapa: React dopiero wtedy).
- Wybór Streamlit, nie Gradio (29.11.2026): KDP Studio to głównie przeglądanie i poprawianie książki między krokami (tabele pomysłów, galerie stron, podglądy), a nie formularz „dane → wynik”. Streamlit ma do tego edytowalne tabele (`st.data_editor`) i stabilne API. Długie zadania i przerywanie, mocną stronę Gradio, i tak obsługuje tu osobny proces (niżej).
- **Kreator zamiast `generate`** (30.11.2026): w UI książka powstaje krok po kroku, a po każdym kroku jest podsumowanie i wybór: popraw, powtórz krok albo przejdź dalej. `generate` (wszystko naraz) zostaje tylko w CLI. Krótsze kroki to krótsze czekanie przed ekranem i wcześniejsze wyłapanie złych pomysłów, zanim zapłacisz za grafiki.

## Zasady

1. **UI i CLI wołają te same usługi (D11).** Każda akcja w UI to wywołanie usługi z `services/`, której używa też CLI; w UI nie ma logiki przypadków użycia. Gdy przycisk potrzebuje czegoś, czego usługi nie umieją, rozszerzenie dostaje usługa i od razu opcja CLI (osobne zgłoszenie, przydatne też w terminalu), potem przycisk. Logika, walidacja i testy zostają w `pipeline/` i usługach.
2. **Wyjątek: pliki, które użytkownik i tak edytuje ręcznie** (`ideas.json`, `aplus/texts.yaml`, plik parametrów książki FR-20). UI zapisuje je atomowo tymi samymi modelami Pydantic co CLI, a CLI sprawdza je przy następnym kroku, jak po edycji w edytorze.
3. **Stan jest w plikach książki** (`manifest.json`, `ideas.json`, `kdp-studio.log`, FR-08, FR-17, NFR-09). UI nie trzyma własnego stanu książki, więc odświeżenie przeglądarki ani restart UI niczego nie gubią.
4. **Płatna akcja tylko po potwierdzeniu.** Przed każdym krokiem z wywołaniami API UI pokazuje plan i szacowany koszt (`--plan --json`, #90) oraz wydatki i limit książki (FR-10). Bez potwierdzenia nic płatnego nie startuje.
5. **Tylko lokalnie.** `kdp-studio ui` uruchamia Streamlit z adresem `127.0.0.1` podanym w argumencie, nie w pliku konfiguracji, i bez zbierania statystyk. Streamlit bez ustawień nasłuchuje na wszystkich interfejsach, a każdy, kto dotrze do UI, może wydawać pieniądze z klucza API. Klucz z `.env` wczytuje polecenie `kdp-studio ui` (`cli.run()`), a proces kroku dziedziczy go w zmiennych środowiskowych, więc po zmianie `.env` trzeba uruchomić UI od nowa. Strony UI klucza nie czytają i nie wyświetlają.
6. **Język:** UI po polsku, jak komunikaty CLI.
7. **Kreator kroków.** Nowa książka idzie krokami FR-17: pomysły → grafiki → strony wstępne → `finalize` → okładka → A+. Po każdym kroku ekran podsumowania pokazuje wynik (np. pomysły z recenzją i różnorodnością, galerię stron z QA), koszt kroku i książki oraz ostrzeżenia, i daje trzy wyjścia: **popraw** (edycja pomysłów, opisu, tekstów A+; UI-5), **powtórz** (cały krok albo wybrane strony i kolumny; UI-4) albo **dalej**. Do kreatora można wrócić w każdej chwili, bo stan jest w plikach książki (zasada 3): otwarta książka pokazuje pierwszy niedokończony krok.

## Architektura

- Moduł `src/kdp_studio/ui/` (strony Streamlit, odczyt plików, uruchamianie procesu), dodatek `ui` w `pyproject.toml` (`uv sync --extra ui`), więc CLI i CI bez UI zostają lekkie (NFR-11). `pipeline/` i usługi nie importują `ui/`, a `ui/` nie importuje `cli.py`; `tests/test_architecture.py` pilnuje tego jak SDK dostawców (NFR-02). W CI dodatek instalują tylko zadanie z mypy, osobne zadanie UI (Linux, macOS i Windows) i scenariusze `@ui` (Linux, NFR-14); pozostałe testy biegną bez niego.
- **Usługi (D11):** UI woła te same funkcje z `services/` co CLI, z żądaniem zbudowanym z formularza (częściowy `BookInput` rozwiązywany przez `resolve_input()`, FR-20) i z własnym adapterem portu `Progress` (pasek postępu, ostrzeżenia na ekranie).
- **Co w procesie UI, a co osobno:** odczyt stanu książki, plan i koszt (`--plan`, #90) oraz walidacja formularza wołają usługi bezpośrednio w procesie Streamlit (szybko, dane strukturalne zamiast tekstu z konsoli). Każdy krok, który zapisuje książkę (bierze `BookLock`), biegnie w osobnym procesie, który woła tę samą usługę: „Stop” kończy proces, co jest pewniejsze niż przerywanie wątku w środku wywołania API, a FR-17 zostawia w manifeście to, co zdążyło się zrobić. Proces zgłasza postęp zdarzeniami (adapter `Progress` piszący do kolejki albo wierszy JSON), stan procesu jest poza sesją (np. `st.cache_resource`), więc odświeżenie strony go nie gubi.
- **Wynik kroku:** obiekt wyniku usługi i jej wyjątki (dane, limit kosztu, błąd dostawcy, książka zajęta) pokazane słowami; CLI mapuje te same wyjątki na kody wyjścia z §9.3.
- **Zajęta książka:** `BookLock` (`.kdp-studio.lock`) pokazany jako zajęta książka, przyciski kroków nieaktywne.
- **Odświeżanie widoku** w trakcie przebiegu przez fragment z `run_every`, nie pętlą z `st.rerun()`.
- **Testy:** `streamlit.testing.v1.AppTest` z fałszywymi usługami albo usługami na fałszywych dostawcach, bez prawdziwych wywołań API; mypy strict obejmuje `ui/`.
- **Scenariusze użycia (NFR-14, [`scenariusze/README.md`](scenariusze/README.md)):** od UI-3 każdy etap dopisuje tag `@ui` i kroki sterownika Selenium dla scenariuszy, które obejmuje; widżety używane w scenariuszach mają stały `key=`, bo Selenium wskazuje je po klasie `st-key-<key>`.

## Etapy

Każdy etap przydaje się sam, nawet gdyby następnego nie było. Najpierw tylko odczyt, potem akcje bez kosztów, na końcu płatne. Kolejność według tabeli: UI-2 przed UI-1 (zmiana 29.11.2026), bo lista bez strony książki daje mało, a strona książki działa sama, więc lista od razu prowadzi do gotowych szczegółów.

| Etap | Zakres | Zgłoszenie | Wywołania API |
|---|---|---|---|
| UI-2 ✅ | Szkielet aplikacji (`kdp-studio ui`, dodatek `ui`, nawigacja) i podgląd książki z parametrem `?book=` w adresie: galeria stron z pomysłem i QA, strony wstępne, okładka, opis, A+, `canva.md`, log | #87 | nie |
| UI-1 ✅ | Lista książek z `output/` jako strona startowa: status, strony, koszt, okładka, A+, opis, cena; kliknięcie otwiera podgląd z UI-2 | #86 | nie |
| D11 ✅ | Warstwa usług: port `Progress`, wyjątki aplikacji, pierwsze usługi `price`, `finalize`, stan książki; CLI przechodzi na nie bez zmiany zachowania (`requirements.md`, §8.1a) | #105 | — |
| UI-3 ✅ | Uruchamianie kroków z UI na usługach bez kosztów: `finalize` w osobnym procesie, `price` w procesie UI; postęp, „Stop”, wynik słowami | #88 | nie |
| CLI ✅ | `images --redo page_07,…`, `aplus --redo-feature N` | #89 | tak |
| CLI ✅ | `--plan` (i `--json`): co zostanie zrobione i szacowany koszt, bez wywołań API (`requirements.md`, FR-10, PR #120) | #90 | — |
| UI-4 ✅ | Wygeneruj ponownie: zaznaczone strony i kolumny A+, plan i koszt, potwierdzenie (PR #121) | #91 | tak |
| UI-5 ✅ | Edycja pomysłów (`ideas.json`), `ideas --redo`, metadane i części opisu KDP (PR #123) | #92 | tak (`--redo`) |
| UI-6 | Nowa książka jako kreator (zasada 7): formularz → plik FR-20 → krok pomysłów → podsumowanie → popraw / powtórz / dalej → grafiki → … → `finalize`; bez `generate` | #93 | tak |
| UI-7 | Okładka, strony wstępne i A+ z opcjami i podglądami | #94 | tak |
| UI-8 | Opublikowana książka (FR-28): przycisk „Opublikowano” z formularzem ASIN i ISBN, znacznik „w sprzedaży”, blokady tytułu, podtytułu, okładki i druku na stronach UI; po usłudze i poleceniu `published` | #119 | nie |

### UI-2: podgląd książki (zrobione)

- **Uruchomienie:** `kdp-studio ui [książka]` (`ui/launch.py`) startuje Streamlita w osobnym procesie. Adres `127.0.0.1` i wyłączone statystyki podaje flagami, które mają pierwszeństwo przed plikiem konfiguracji i zmiennymi Streamlita. Wyłącza też pytanie o e-mail i przycisk „Deploy”. Ctrl+C kończy UI z kodem 0. Brak dodatku `ui` albo katalog bez `manifest.json` to kod 1.
- **Wybór książki:** bez argumentu UI zaczyna od listy książek (UI-1), a z argumentem od podanej książki; lista pokazuje wtedy książki z katalogu, w którym leży podana. Książkę wskazuje `?book=<nazwa katalogu>`, a lista w panelu bocznym zmienia adres. Otworzyć można tylko książkę z tej listy: ścieżka w `?book=` to błąd na stronie, bo podgląd A+ uruchamia skrypt z pliku HTML książki, więc link z obcej strony nie może wskazać dowolnego katalogu.
- **Dane:** `book_state()`, `book_names()` i `recent_events()` z `services/state.py`. Uszkodzony `manifest.json` to błąd na stronie. Przy uszkodzonym `ideas.json` reszta książki jest widoczna, a zamiast uszkodzonej grafiki pojawia się komunikat.
- **Karty:** Strony, Strony wstępne, Okładka, Metadane i opis, A+ Content, Canva, Log. Strona liczy tylko otwartą kartę. Gdy nie ma gotowej strony, galeria pokazuje surową grafikę. Miniatury są zapamiętywane według ścieżki i czasu zmiany pliku.
- **Kopiowanie:** metadane i `description.html` mają przycisk kopiowania Streamlita. `aplus.html` jest w ramce z działającymi przyciskami „Kopiuj”. Jego grafiki program wpisuje w stronę jako `data:`, bo ramka nie zna katalogu książki.
- **Adres strony:** `/ksiazka?book=…` (przed UI-1 było `/?book=…`). Link „Wszystkie książki” na górze strony wraca do listy.

### UI-1: lista książek (zrobione)

- **Adres i katalog:** lista jest stroną startową (`/`). Pokazuje książki z `output/` albo z katalogu `kdp-studio ui --output-dir <katalog>`. Ustawienia nie mają katalogu książek, dlatego inny katalog podaje się flagą o tej samej nazwie co w `ideas` i `generate`. `--output-dir` razem z książką albo z katalogiem, którego nie ma, to kod 1.
- **Dane:** `book_list()` z `services/state.py` czyta same manifesty, przy każdym wyświetleniu strony. Książka, której manifestu nie da się odczytać, ma na liście swój błąd i też otwiera się jej strona.
- **Pola:** temat, status, katalog, data zmiany (`updated_at`), profile wieku, stylu i formatu, rynek, druk jedno- albo dwustronny, liczba stron gotowych, surowych, czekających i nieudanych, koszt, okładka, A+, długość opisu oraz cena minimalna i progowa z tantiemą, z sekcji `pricing` manifestu. Książka bez tej sekcji ma „nie policzona (price albo finalize)”, bo zapisują ją te dwa polecenia (FR-16). Limit kosztu to `input.max_cost`, czyli limit z kroku 1; starsze manifesty go nie mają (wtedy „niezapisany”), a następne polecenie może dostać inny. Książka z blokadą ma plakietkę „trwa krok”.
- **Kolejność i filtr:** domyślnie od ostatnio zmienionej, do wyboru też temat od A do Z (z polskimi literami) i koszt. Filtr przyjmuje kilka statusów naraz, także „uszkodzony manifest”. Uszkodzone książki są zawsze na końcu, bo nie mają danych do sortowania. Wybór zostaje po powrocie ze strony książki, a odświeżenie strony go zeruje.
- **Książka z polecenia:** `kdp-studio ui <książka>` przenosi z `/` na stronę książki raz na uruchomienie UI, a nie raz na sesję. Odświeżenie strony w przeglądarce zaczyna nową sesję, więc inaczej odświeżenie listy otwierałoby książkę.

### UI-3: składanie i cena (zrobione)

- **Składanie:** karta „Składanie” ma wybór druku (jednostronny albo dwustronny) i przycisk, który uruchamia `finalize_book()` w osobnym procesie. Wybór druku zaczyna od trybu z manifestu i wraca do niego po zmianie książki albo trybu, np. w CLI, żeby stary wybór nie zmienił druku po cichu.
- **Proces kroku** (`ui/step_process.py`): adapter jak CLI, bez Streamlita. Ze stdin czyta krok i żądanie usługi, na stdout pisze zdarzenia, po jednym obiekcie JSON w wierszu: PID, zdarzenia portu `Progress`, na końcu wynik usługi albo jej wyjątek. UI odtwarza z nich ten sam obiekt wyniku albo wyjątek, więc kody wyjścia procesu nie mają znaczenia dla usług. Nieoczekiwany wyjątek trafia do terminala z `kdp-studio ui`. Nowy krok to wpis w `STEPS`.
- **Przebieg** (`ui/step_runner.py`): `StepRunner` trzyma trwający albo ostatni przebieg każdej książki, najwyżej jeden naraz. Jest jeden na proces UI (`st.cache_resource`), więc odświeżenie strony i druga karta pokazują ten sam przebieg. Zdarzenia czyta osobny wątek. Zamknięcie UI kończy też trwający krok.
- **Panel kroku** jest nad kartami książki i widać go z każdej z nich: postęp, ostatni komunikat i „Stop”, a po końcu wynik, czas, ewentualny koszt, ostrzeżenia i cały przebieg. Panel odświeża się co sekundę (fragment z `run_every`), a po końcu kroku raz odświeża całą stronę.
- **„Stop”:** na Linuksie i macOS proces dostaje SIGTERM i kończy się jak po Ctrl+C: usługa zdejmuje blokadę i sprząta pliki tymczasowe. Gdy nie skończy w 5 s, jest zabijany; na Windowsie jest zabijany od razu. Zabity proces zostawia blokadę. Usługa `close_dead_session()` zdejmuje ją dopiero po końcu procesu i tylko wtedy, gdy PID w pliku blokady to PID, który podał sam proces (w venv na Windowsie `Popen.pid` to PID programu startowego). W logu książki zostaje wtedy zdarzenie `step_killed`. Tak samo kończy się awaria procesu. Zrobione strony zostają, a następne uruchomienie robi resztę (FR-17).
- **Wyniki słowami:** „gotowe”, „częściowo”, „błąd danych”, „książka zajęta”, „przekroczony limit kosztu”, „błąd dostawcy”, a gdy proces skończył się bez wyniku: „zatrzymane” albo „awaria” z kodem wyjścia.
- **Zajęta książka:** gdy trwa krok z UI albo z terminala, wybór druku i przycisk są nieaktywne. Przy kroku spoza tego UI strona mówi też, który plik usunąć, jeśli nic już nie działa. Gdy ktoś zajmie książkę tuż przed kliknięciem, usługa odmawia („książka zajęta”).
- **Cena:** karta „Cena” woła `check_price()` w procesie strony, także w trakcie kroku, bo ta usługa nic nie zapisuje (cenę w manifeście zapisuje `price_book()`, czyli polecenie `price`, i składanie). Rynki wybiera się z listy (bez wyboru: rynek książki), a własną cenę można wpisać z kropką albo przecinkiem. Komunikaty nazywają pole „Twoja cena” zamiast `--price`: nazwę podaje żądanie (`names`).
- **Klucze widżetów (NFR-14):** `step_panel`, `step_outcome`, `step_stop`, `step_close`, `finalize_sided`, `finalize_start`, `price_markets`, `price_value`, `price_market_<rynek>`, karty książki `book_tabs` i pozycja listy `open_<katalog>`. Scenariusze `@ui` tego etapu to składanie po ponownym generowaniu strony i cena (#100).

### UI-4: wygeneruj ponownie (zrobione)

- **Usługi:** kroki `images` i `aplus` przeszły z `cli.py` do `services/images.py` i `services/aplus.py` (D11), a CLI woła je bez zmiany komunikatów i kodów wyjścia. Obie mają funkcję planu (`images_plan()`, `aplus_plan()`), z której korzysta też `--plan` (#90). Dostawców tworzy `ProviderFactory` z `services/providers.py`.
- **Wybór:** każda strona w galerii ma pole „Wygeneruj ponownie”, a karta A+ Content pokazuje nad podglądem kolumny z grafiką z modelu (#80) z takim samym polem. Gdy coś jest zaznaczone, nad galerią pojawia się ramka z listą, przełącznikiem QA i jakością grafiki. Obie zaczynają od wartości z manifestu (QA i jakość ostatnich grafik), a bez nich od `settings.yaml`.
- **Plan i koszt:** „Pokaż plan i koszt” woła usługę planu w procesie strony, bez wywołań API i bez zapisu. Ramka pokazuje pozycje z powodem, wywołaniami i kosztem, szacowany koszt kroku (bez ponowień i najwyżej z ponowieniami QA), wydatki książki i jej limit (FR-10) oraz uwagi planu. Zmiana wyboru albo opcji chowa plan, więc potwierdzenie zawsze dotyczy tego, co widać.
- **Potwierdzenie:** płatny krok startuje dopiero przyciskiem „Potwierdź: wygeneruj za $…” pod planem, w osobnym procesie jak składanie (UI-3), i czyści wybór. Gdy książka wydała już limit albo plan nie ma wywołań API, przycisk jest nieaktywny. Błąd planu (np. A+ bez okładki) jest w ramce zamiast przycisku.
- **Kolumny A+:** UI podaje usłudze kolorowaną stronę i tabelę porównawczą odtworzone z manifestu (`previous_options()`), żeby ponowienie nie zmieniło reszty A+. W CLI te opcje trzeba podać jak poprzednio.
- **Odrzucone próby:** pod stroną jest rozwijana lista prób odrzuconych przez QA (`rejected/<strona>_tryN.png`), a pod kolumną A+ wcześniejsze i odrzucone grafiki (`aplus/rejected/features_N_tryK.png`). Miniatury powstają dopiero po rozwinięciu. `images --redo` nadpisuje grafikę strony bez kopii (FR-17), więc starej strony na tej liście nie ma; starą grafikę kolumny `aplus --redo-feature` odkłada.
- **Wynik:** panel kroku pokazuje nowe, nieudane i odrzucone strony albo stan grafik i tekstów A+, a po nowych stronach przypomina o ponownym złożeniu książki.
- **Klucze widżetów (NFR-14):** pola wyboru `redo_page_<strona>` i `redo_feature_<kolumna>`, ramki `redo_pages` i `redo_features`, a w nich `<ramka>_qa`, `<ramka>_quality`, `<ramka>_plan`, `<ramka>_cost` (plan), `<ramka>_confirm` i `<ramka>_cancel`; rozwijane listy prób `rejected_<strona>` i `rejected_feature_<kolumna>`. Scenariusze `@ui` tego etapu to ponowne wygenerowanie strony i plan z kosztem (`ponowne-generowanie.feature`).

### UI-5: poprawki pomysłów i opisu (zrobione)

- **Usługa:** `services/ideas.py` (D11). `ideas --redo` przeszło z `cli.py` do `redo_ideas()` bez zmiany komunikatów i kodów wyjścia, a `redo_ideas_plan()` daje plan z kosztem także w CLI: `ideas <książka> --redo idea_07 --plan [--json]` (#90). Zapis poprawek to `save_ideas()`: cała treść `ideas.json` po poprawce, ten sam model Pydantic co CLI, kontrola przypisania stron (`check_assignment()`) i chronionych nazw (FR-21, te same funkcje co w kroku grafik), zapis atomowy pod blokadą książki. Zły plik to błąd danych i nic się nie zmienia.
- **Zapis w procesie strony:** to krótki zapis pliku, który użytkownik i tak edytuje ręcznie (zasada 2), bez wywołań API, więc nie potrzebuje osobnego procesu. Blokada chroni przed krokiem uruchomionym w tej samej chwili, a suma pliku sprzed poprawki (`BookState.ideas_sha256`) przed nadpisaniem zmian z edytora albo z kroku: inny plik na dysku to odmowa z prośbą o odświeżenie.
- **Karta „Pomysły”:** dwie tabele (`st.data_editor`): pomysły stron z grafiką i reszta (strony bez grafiki i zapas QA). Kolumny: strona (albo „zapas”), id, tytuł, scena, przedmioty (po przecinku), postać, liczba postaci, czynność, miejsce, bohaterowie (FR-27, gdy książka ich ma) i źródło (model albo Twoja scena, FR-26). Do promptu grafiki trafia tylko scena (FR-04), więc w pierwszej tabeli scena jest tylko do odczytu: zmiana zrobiłaby nową, płatną grafikę bez planu kosztu. Strona, id i źródło są tylko do odczytu w obu tabelach, a wierszy nie da się dodać ani usunąć (przypisanie stron wynika z kolejności i id). Zapis pokazuje błędy przy tabeli i zostawia poprawki; po udanym zapisie tabele biorą nową treść pliku. Gdy plik zmieni się gdzie indziej, niezapisane poprawki znikają.
- **Nowe pomysły od modelu:** lista pomysłów do wymiany (tylko od modelu, bez scen użytkownika), przełącznik weryfikacji (domyślnie jak w kroku 1), „Pokaż plan i koszt” i „Potwierdź: wymień za $…”, jak w UI-4. Krok biegnie w osobnym procesie (`ideas` w `STEPS`). Strona z grafiką zachowuje starą grafikę, a panel kroku podpowiada, że nową da zaznaczenie strony w galerii.
- **Metadane i opis:** na karcie „Metadane i opis” rozwijany formularz: tytuł, podtytuł, słowa kluczowe (po jednym w wierszu, najwyżej 7), hasło, akapit, korzyści (po jednej w wierszu) i zdanie na koniec. Części opisu przechodzą przez `sanitize_inline()` (tylko `<b>`, `<i>`, `<u>`; inny znacznik to błąd), zwykły opis (tylna okładka) to znów hasło z akapitem, plan słów kluczowych (FR-03) zostaje tylko dla słów, które zostały, a tytuł z podtytułem ponad 200 znaków to błąd. Ostrzeżenia FR-03 (odbiorcy w podtytule, długość, słowa kluczowe, treści niezgodne z zasadami KDP) są przy formularzu. Zmienione metadane od razu składają nowy `description.html` tą samą funkcją co `finalize` (bez wywołań API); `finalize` składa go jeszcze raz z aktualnymi faktami. Okładka i strony wstępne z tytułem powstają od nowa dopiero w swoich krokach.
- **Klucze widżetów (NFR-14):** karta `Pomysły`, tabele `ideas_locked` i `ideas_free`, przycisk `ideas_save` i wynik `ideas_save_result`; wymiana pomysłów `redo_ideas_select`, ramka `redo_ideas` z `redo_ideas_review`, `redo_ideas_plan`, `redo_ideas_cost`, `redo_ideas_confirm`, `redo_ideas_cancel`; formularz `metadata_edit` (rozwijany), `metadata_form`, pola `meta_title`, `meta_subtitle`, `meta_keywords`, `meta_headline`, `meta_about`, `meta_benefits`, `meta_closing`, przycisk `meta_save` i wynik `meta_save_result`. Scenariusze `@ui` tego etapu: plan wymiany pomysłu, nowy pomysł z nową grafiką i poprawiony tytuł w opisie KDP (`poprawki-pomyslow.feature`). Edycji komórek tabeli scenariusze nie obejmują (siatka rysowana na `canvas`); sprawdzają ją testy `AppTest`.

### UI-8: opublikowana książka (plan)

- **Kolejność (zasada 1):** najpierw usługa `services/published.py` i polecenie `kdp-studio published`, potem przycisk. Szczegóły w `requirements.md`, FR-28.
- **Formularz:** przycisk „Opublikowano” w nagłówku książki otwiera okno z polami ASIN (obowiązkowy), ISBN i data. Zapis woła `mark_published()` w procesie strony, jak zapis pomysłów w UI-5, a błąd danych zostaje przy polu. Po zapisie nagłówek pokazuje „w sprzedaży” z linkiem do produktu i przyciski „Popraw” i „Cofnij oznaczenie”.
- **Blokady:** tytuł i podtytuł w formularzu metadanych są tylko do odczytu; składanie z innym drukiem i nowa okładka wymagają zaznaczenia „Zmieniam mimo publikacji” (`--force`).
- **Klucze widżetów (NFR-14):** `published_open`, `published_asin`, `published_isbn`, `published_date`, `published_save`, `published_result`, `published_badge`, `published_edit`, `published_remove`, `published_force` (przy składaniu i okładce z przedrostkiem karty).

**Kryterium wyjścia etapu 4 roadmapy:** po UI-6 książkę od tematu do `interior.pdf` i `cover.pdf` da się zrobić bez terminala. UI-7 dokłada resztę poleceń.

## Poza zakresem

- Wielu użytkowników, logowanie, praca na serwerze, udostępnianie przez internet.
- Edycja grafik w UI (rysowanie, kadrowanie): poprawki obrazów nadal w zewnętrznym programie, a CLI wykrywa ręcznie podmienione pliki (FR-17).
- Publikacja w KDP z UI.
