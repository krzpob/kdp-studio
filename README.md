# KDP Studio

Automat do generowania kolorowanek pod Amazon KDP: LLM wymyśla zawartość stron, model obrazu generuje line art, a pipeline przygotowuje grafiki do druku (300 DPI).

Specyfikacja MVP: [`docs/requirements.md`](docs/requirements.md).

## Uruchomienie

Wymaga Pythona ≥ 3.12 i [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run kdp-studio generate --theme "Dinozaury" --age przedszkole --style kawaii --format square --pages 30
```

`generate` waliduje parametry (FR-01, FR-02), wymyśla pomysły na strony i metadane książki (FR-03) i weryfikuje je (FR-03a, FR-03b), a potem generuje grafiki (FR-05) i zamienia je w gotowe strony (FR-06). Gotowe strony to `page_XX.png` w pełnym wymiarze druku KDP (300 DPI, czysta czerń i biel, marginesy według tabeli KDP), do zaimportowania w Canvie i rozciągnięcia na całą stronę. Wszystko trafia do `output/<temat>_<wiek>_<styl>_<format>/`. Wersje wektorowe są w `svg/`, a surowe wyniki modelu w `raw/`. Obok stron powstaje `canva.md` z instrukcją składania tej książki w Canvie (wymiar projektu, kolejność stron, ustawienia eksportu) i `manifest.json` z parametrami, modelami i statusem każdej strony.

Uwaga: każda strona to płatne wywołanie modelu obrazu (ok. $0.045 za grafikę w jakości `medium`, czyli ok. $2.30 za 50 grafik). Jakość ustawisz flagą `--image-quality` albo w `config/settings.yaml`, tam też jest model. Potrzebny jest klucz API OpenAI (osobny od abonamentu ChatGPT) w zmiennej `OPENAI_API_KEY` albo w pliku `.env`:

```bash
echo 'OPENAI_API_KEY=sk-...' > .env
```

Po weryfikacji pomysłów program sprawdza różnorodność całej książki (FR-03b): ile scen ma kilka postaci i czy te same czynności, miejsca albo przedmioty nie powtarzają się na zbyt wielu stronach. Rozkład liczy program z cech, które model podaje przy każdym pomyśle, a braki naprawia najpierw zamianą z zapasem, potem jedną poprawką modelu. Limity ustawisz w `config/settings.yaml` (`diversity`) i w profilach wieku (`multi_subject_share`), a rozkład jest w `ideas.json` (`diversity`).

### Generowanie krokowe (FR-17)

`generate` to trzy kroki po kolei. Każdy możesz uruchomić osobno i między nimi przejrzeć oraz poprawić wynik:

```bash
uv run kdp-studio ideas --theme "Dinozaury" --age przedszkole --style kawaii --format square --pages 30
uv run kdp-studio images output/dinozaury_przedszkole_kawaii_square --image-quality low
uv run kdp-studio finalize output/dinozaury_przedszkole_kawaii_square
```

- **Po `ideas`** (pomysły, prompty i manifest, bez grafik, więc tanio) możesz poprawić `scene` w `ideas.json`, usunąć pomysły albo zmienić ich kolejność. Pierwsze pomysły to strony, reszta to zapas. `kdp-studio ideas <katalog> --redo idea_07,idea_19` wymyśla nowe pomysły w miejsce wskazanych.
- **Po `images`** przejrzyj `raw/`. `kdp-studio images <katalog> --redo page_07,page_12` (albo `7,12`) rysuje wskazane strony od nowa, z tych samych pomysłów. Robi przy tym też inną brakującą pracę, jak zwykłe `images`. Nowa grafika zastępuje plik w `raw/`, także Twoją poprawioną wersję, więc jeśli chcesz ją zachować, najpierw ją skopiuj. Zamiast `--redo` możesz w `manifest.json` ustawić stronie `"action": "regenerate"` albo zmienić `idea_id` na pomysł z zapasu. Możesz też usunąć plik z `raw/` albo podmienić go na własną poprawioną wersję: program ją wykryje i zostawi. Kolejne `kdp-studio images` wykona tylko to, co się zmieniło.
- **`finalize`** nie wywołuje API, więc możesz go powtarzać przy strojeniu obróbki w `config/ages.yaml`.

Każdy krok bez zmian nic nie robi, a przerwany krok wznawiasz, uruchamiając go ponownie.

### Własne sceny (FR-26)

Masz własne opowiadania albo gotowe pomysły? Opisz sceny w pliku YAML, w dowolnym języku. Książka będzie miała po jednej stronie na scenę, w tej samej kolejności:

```yaml
# sceny.yaml
- title: Poranek w norce
  scene: Lisek przeciąga się w łóżku z liści, a przez okno zagląda sikorka.
  elements: [łóżko z liści, okno, sikorka]   # opcjonalnie
- title: Rejs po rzece
  scene: Lisek i bóbr płyną małą łódką po spokojnej rzece.
```

```bash
uv run kdp-studio ideas --theme "Przygody liska" --age przedszkole --style kawaii --scenes sceny.yaml
```

`--scenes` działa też w `generate`, a w pliku parametrów książki (FR-20) klucz `scenes` przyjmuje listę albo ścieżkę. `--pages` nie trzeba podawać, a inna liczba niż liczba scen to błąd. Jedno wywołanie modelu tłumaczy sceny na angielski, tworzy metadane i dopisuje kilka scen zapasowych. Weryfikacja i kontrola różnorodności tylko ostrzegają o Twoich scenach, niczego w nich nie zmieniają. Przed `images` przejrzyj tłumaczenia w `ideas.json` i tam je popraw: `--redo` działa tylko dla scen zapasowych.

Z `--qa` strona, której nie uda się narysować z Twojej sceny, może dostać scenę zapasową wymyśloną przez model (`"source": "model"` w `ideas.json`). `images` ostrzega o każdej takiej zamianie i podaje, jak wrócić do swojej sceny.

### Bohaterowie książki (FR-27)

Chcesz mieć te same postacie na większości stron? Opisz bohatera w pliku. Wygląd napisz po angielsku, bo trafia bez tłumaczenia do promptu każdej strony:

```md
# Look
small ginger kitten with a striped scarf and a bell on the collar

# Name
Feliks

# Personality
ciekawski, trochę niezdarny
```

```bash
uv run kdp-studio ideas --theme "Zimowe przygody" --age przedszkole --style kawaii --character @bohaterowie/feliks.md
```

Flagę możesz powtórzyć, najwyżej dla 3 bohaterów. Jeśli wystarczy sam wygląd, wpisz go zamiast pliku: `--character "plump badger with round glasses"`. Plik może też być w YAML, z polami `look`, `name` i `personality`. W pliku parametrów książki (FR-20) `characters` to lista takich opisów albo ścieżek (`file: bohaterowie/feliks.md`), a w pliku scen (FR-26) możesz dodać do sceny `characters: [Feliks]`.

Imię i charakter dostaje tylko model, który wymyśla sceny. Model obrazu mógłby napisać imię na stronie, dlatego program zamienia je w promptach na początek opisu wyglądu, np. „the small ginger kitten”. Nazwy użyte zamiast imion pokazuje przed pierwszym wywołaniem API. Najlepiej sprawdza się imię z jednego słowa.

Bohaterowie mają być na co najmniej 70% stron (`diversity.character_share` w `settings.yaml`). Program to liczy, a gdy ich brakuje, próbuje poprawić pomysły. `--qa` odrzuca strony, na których brakuje bohatera albo jego stroju lub znaków szczególnych. Twarz i proporcje mogą się jednak różnić między stronami. Nie opisuj znanych postaci ani prawdziwych osób: nazwę z listy chronionych nazw (FR-21) w opisie bohatera program odrzuca przed pierwszym wywołaniem API, ale prawdziwych osób nie rozpozna.

### Strona „This book belongs to…” (FR-14)

Polecenie `kdp-studio belongs-to <katalog>` dodaje do książki stronę wstępną z miejscem na imię właściciela, w motywie i stylu kolorowanki. Działa po kroku `images`, także na książce już gotowej, i wtedy odświeża `canva.md`. `generate --belongs-to-page` robi to samo jako krok między `images` a `finalize`. Model obrazu rysuje tylko ramkę z elementami motywu wokół pustej tabliczki. Napis „This book belongs to:” i linię na imię wpisuje program czcionką Fredoka (SIL OFL, `assets/fonts/`). Dla najmłodszych są to litery konturowe, które też można pokolorować.

Jeśli tabliczka z modelu nie jest pusta, program generuje ramkę ponownie, najwyżej 2 razy. Potem przechodzi na układ zapasowy: grafika pierwszej strony książki u góry i napis pod nią. Wynik to `front_belongs_to.png` w katalogu książki, który w Canvie jest pierwszy na liście. `canva.md` mówi, że to druga strona wstępna. Napis, pole na tekst i czcionkę ustawisz w `config/settings.yaml` (`belongs_to_page`), a wielkość liter i miejsca na imię w profilach wieku (`belongs_to`). Strona kosztuje jedną grafikę plus ewentualne ponowienia. Po zmianie napisu albo czcionki wystarczy ponownie uruchomić `belongs-to`: program przerysuje tekst bez nowej grafiki. `belongs-to --remove` usuwa stronę z książki (surowa grafika zostaje), a `action: regenerate` we wpisie `front_matter.belongs_to` w manifeście zamawia nową ramkę.

```bash
uv run kdp-studio belongs-to output/<książka> [--qa] [--image-quality low] [--max-cost 1.00]
uv run kdp-studio belongs-to output/<książka> --remove
```

### Okładka (FR-15)

```bash
uv run kdp-studio cover output/<książka> [--cover-page 07] [--thumbnails 03,12,21] \
  [--template PAPERBACK_8.500x8.500_104_BW_WHITE_en_US.png] [--qa] [--back-text] [--spine-band] \
  [--title-color palette|config] [--title-style ribbon|band|color|none] [--tagline "An ABC Adventure"]
```

`cover` składa okładkę paperback do KDP w `output/<książka>/cover/`. Wymiary (grzbiet z liczby stron, spad, linie zgięcia, strefy bezpieczne, pole kodu kreskowego) liczy wzorami KDP. Opcjonalny szablon z kalkulatora okładek KDP tylko je sprawdza: szablon dla innej liczby stron albo innego formatu to błąd.

Przód powstaje ze szkicu: grafika wybranej strony z pustym pasem u góry trafia do modelu obrazu jako referencja. Model ją koloruje i dorysowuje tło do krawędzi spadu. Program nakłada na kolor ostre kontury 300 DPI, jeśli kontury modelu się nie przesunęły, a potem wpisuje tytuł i podtytuł czcionką Fredoka: kolorowe litery z czarnym obrysem. Sprawdza też, czy tytuł jest czytelny w miniaturze 160 px z wyników Amazon. Kolorowanie to jedna płatna grafika (plus ponowienia przy błędach) i liczy się do `--max-cost`. `--no-color` daje bezpłatny szkic.

Przód jest projektowany pod miniaturkę z wyników wyszukiwania. Tytuł zajmuje ok. 80% szerokości przodu (`cover.title_width`): krótki rośnie, długi maleje albo dzieli się na dwie linie, a granicą jest wysokość pasa tytułu. Litery dostają kolor z pokolorowanej grafiki: nasycony, inny niż tło za tytułem i stabilny w druku (podtytuł drugi taki kolor albo biel); `--title-color config` wraca do kolorów z `cover.title_fill_rgb` i `subtitle_fill_rgb`. Prompt kolorowania prosi o 3–6 mocno kontrastujących kolorów, a program liczy główne kolory przodu (`cover.palette` w manifeście) i ostrzega, gdy jest ich więcej niż 6. `cover/thumb.png` to przód w szerokości 160 px, tak jak w wynikach Amazona; z `--qa` model z wizją ocenia też tę miniaturkę.

Fraza rodzaju książki rynku („Coloring Book”) z tytułu jest wyróżniona (`--title-style`, domyślnie `cover.title_layout.type_style: ribbon`): `ribbon` to wstążka, `band` pasek, `color` linia w innym kolorze, `none` cały tytuł jednakowo. Słowa zostają w kolejności tytułu z metadanych, jak wymaga KDP: fraza z końca tytułu trafia na dół przodu (z podtytułem w pasie tytułu zostaje nad nim), a fraza ze środka między linie tytułu. `--tagline` dodaje hasło po łuku u dołu; to tekst spoza tytułu, który KDP może zakwestionować. Zmiana samego stylu albo hasła składa okładkę z zapisanych grafik, bez kosztu.

Bez `--cover-page` i `--thumbnails` strony proponuje model z wizją: program składa arkusz kontaktowy z ponumerowanymi miniaturami gotowych stron (`cover/raw/contact_sheet.png`), a model wybiera przód, miniatury tyłu i uzasadnia wybór. `--no-select-pages` bierze pierwszą stronę i strony rozłożone po książce.

Tył i grzbiet to drugie wywołanie modelu obrazu, z gotowym przodem jako referencją. Model z wizją podaje wcześniej wysokość horyzontu i kolory tła przy lewej krawędzi przodu, a prompt każe je kontynuować. Program sprawdza styk grzbietu z przodem (różnica kolorów ΔE w pasach poziomych, najwyżej `seam_max_delta_e`, domyślnie 10, i położenie horyzontu), w razie potrzeby ponawia (najwyżej `max_retries`), a na koniec wygładza przejście po stronie grzbietu. Na tle tyłu są miniatury stron w ramkach, z dala od pola kodu, opcjonalnie opis książki z metadanych (`--back-text`), a na grzbiecie tytuł, gdy książka ma co najmniej 100 stron.

Gdy po wszystkich próbach styk nadal się nie zgadza, wygładzenie może nie ukryć szwu. Z `--spine-band` (także w `generate --cover` i w sekcji `cover` pliku książki; na stałe `cover.spine_band.enabled`) program zakrywa wtedy grzbiet jednolitym pasem, który zachodzi po 0,125" na tył i przód. Kolor bierze z przodu okładki: taki, który zajmuje co najmniej 1% okładki, odróżnia się od tła po obu stronach i nie zmienia się mocno w druku. Najchętniej wybiera czerwony (`hue`), a bez niego najbardziej nasycony. Własny kolor ustawisz w `color_rgb`. Gdy żaden kolor się nie nadaje, zostaje wygładzenie z ostrzeżeniem; pomaga wtedy mniejsze `min_share` albo `color_rgb`.

Kolorowa okładka to 2 płatne grafiki (przód, tył z grzbietem) i 1–3 tanie oceny modelem z wizją (wybór stron, ocena przodu, opcjonalnie QA); wszystko liczy się do `--max-cost`. Z `--qa` model z wizją sprawdza gotową okładkę: czy model obrazu nie dorysował tekstu, czy przód pokazuje wybraną stronę i czy tył pasuje stylem. Odrzucenie zapisuje pliki, ale kończy się kodem 2 (`cover.status: qa_failed`), żebyś obejrzał `cover.png` przed wysłaniem do KDP.

Wynik:
- `cover.pdf` w CMYK do przesłania do KDP;
- `cover.png` i `front.png` w RGB;
- `cover_preview.png` ze strefami i szablonem;
- `cover_proof.png` (symulacja druku) i `cover_gamut.png` (miejsca, gdzie kolor zmieni się w druku).

Okładkę może też zrobić `generate --cover` jako ostatni krok, po `finalize` (domyślnie `cover.in_generate: false` w `config/settings.yaml`). Strony wybiera wtedy model z wizją, pozostałe ustawienia okładki pochodzą z `settings.yaml`, a jej koszt liczy się do tego samego `--max-cost`. Okładka powstaje tylko wtedy, gdy wszystkie strony są gotowe; w przeciwnym razie `generate` ją pomija, a po dokończeniu książki uruchamiasz `cover`.

Do konwersji CMYK służy profil ICC. KDP żadnego nie podaje. Domyślny profil SWOP 2013 (`assets/icc/SWOP2013C3_CRPC5.icc`, z rejestru ICC) jest w repozytorium, bo jego licencja pozwala go udostępniać bez zmian (szczegóły w `assets/icc/README.md`). Własny profil, np. U.S. Web Coated (SWOP) v2 z pakietu Adobe, którego nie wolno dołączać do repozytorium, wskazujesz w `.env`:

```bash
echo 'KDP_STUDIO_CMYK_PROFILE=~/icc/USWebCoatedSWOP.icc' >> .env
```

Zmienna ma pierwszeństwo przed `cover.cmyk.profile` w `config/settings.yaml`, a `.gitignore` pomija wszystkie pliki `*.icc` poza domyślnym. Ostateczną kontrolą kolorów jest egzemplarz próbny z KDP.

### Strony wstępne (FR-23)

Przed kolorowankami są strony wstępne: [1] strona 1, [2] prawa autorskie, a z instrukcją (domyślnie) także [3] instrukcja i [4] pusta strona. Strona 1 to tytułowa do kolorowania (`--first-page title`: scena z motywem książki i tytuł konturowymi literami) albo „This book belongs to…” (`--first-page belongs-to`, domyślnie). Instrukcja ma teksty w języku rynku i ilustrację z główną postacią książki. Strony z modelem obrazu robi polecenie `front-matter` albo krok `generate` (`--no-front-matter` go wyłącza); bez niego `finalize` robi stronę 1 z samym tytułem i instrukcję z grafiką zapasową. Prawa autorskie wpisuje program w `finalize`, czcionką Noto Sans 12 pt nad dolnym marginesem; tekst (`--copyright minimal|short|full`) jest w `config/markets.yaml` (`texts`, dziś po polsku, angielsku i niemiecku), a właściciela praw podajesz raz w `publisher.copyright_owner` w `config/settings.yaml` albo flagą `--copyright-owner`. Bez właściciela nowa książka nie powstanie.

```bash
uv run kdp-studio front-matter output/<książka> [--first-page title|belongs-to] [--no-instructions] [--qa]
uv run kdp-studio front-matter output/<książka> --redo   # nowe grafiki stron wstępnych, także aktualnych
uv run kdp-studio finalize output/<książka>
```

### Plik parametrów książki (FR-20)

Zamiast wielu flag możesz podać jeden plik YAML z parametrami książki; flagi w wierszu poleceń nadpisują jego wartości (flaga > plik > `config/settings.yaml`). Klucze to nazwy flag `generate` z podkreśleniem zamiast myślnika; strony wstępne, strona FR-14 i okładka mają sekcje `front_matter`, `belongs_to` i `cover` (`cover: true` włącza okładkę w `generate`). Literówka w kluczu kończy się błędem ze ścieżką klucza, a ścieżki względne w pliku liczą się od jego katalogu. Jako plik nadaje się też `manifest.json` innej książki: manifest zapisuje skuteczne wartości wszystkich kluczy, użyty plik i klucze nadpisane flagami.

```yaml
# ksiazki/kotki.yaml
theme: Świąteczne kotki
age: wczesnoszkolne
style: cozy
format: square
pages: 30
qa: true
cover:
  enabled: true
  back_text: true
```

```bash
uv run kdp-studio generate --config-file ksiazki/kotki.yaml --pages 40
uv run kdp-studio images output/<książka> --config-file ksiazki/kotki.yaml
uv run kdp-studio ideas --config-file output/<książka>/manifest.json --theme "Kotki w ogrodzie"
```

`images`, `belongs-to`, `front-matter` i `cover` biorą z pliku ustawienia swojego kroku, a temat, wiek, styl, format, liczba stron, rynek, własne sceny i bohaterowie muszą się zgadzać z książką.

### A+ Content (FR-24)

`kdp-studio aplus <katalog>` przygotowuje grafiki i teksty modułów A+ Content (obrazki i teksty pod opisem na stronie Amazona). Wymaga gotowych stron i okładki (`kdp-studio cover`). Grafiki składa program z okładki i stron, bez API:
- wachlarz okładek na tle wybranym tak, żeby okładki się z nim nie zlewały;
- nakładka z faktami z manifestu (liczba kolorowanek, druk, format);
- 3 albo 4 kolumny ze stronami książki albo, z `--feature-images`, z grafikami z modelu obrazu (patrz niżej);
- drugi mockup ze stronami wnętrza albo tabela porównawcza Twoich książek.

Teksty pól pisze model jednym wywołaniem, a program sprawdza zakazane w A+ sformułowania (nacisk czasem, święto jako termin albo okazja do zakupu, przechwałki, ceny) i limity znaków edytora. Wynik to katalog `aplus/` z obrazami JPG, plik `aplus/texts.yaml` (ręczne poprawki zostają przy kolejnym uruchomieniu) i podgląd `aplus.html` z przyciskiem „Kopiuj” przy każdym polu. Baner wydawcy (600 × 180) przygotowujesz sam i wskazujesz w `aplus.logo`. Amazon wymaga tekstu alternatywnego przy każdej grafice: dla grafik programu pisze go model (opis tego, co widać, do 99 znaków, bo tyle przyjmuje pole edytora, bez słów kluczowych), a dla banera wpisujesz go w `aplus.logo_alt`. Alt text jest w `texts.yaml` i w podglądzie pod każdą grafiką.

```bash
uv run kdp-studio aplus output/<książka> [--color-page] [--feature-images] [--qa] [--config-file ksiazki/kotki.yaml]
uv run kdp-studio aplus output/<książka> --layout banners     # trzy duże banery z napisami na obrazie
uv run kdp-studio aplus output/<książka> --redo-feature 2,3   # nowe grafiki z modelu w kolumnach 2 i 3
```

**Układ banerów** (`--layout banners` albo `aplus.layout` w ustawieniach lub pliku książki): zamiast wachlarza, nakładki i kolumn są trzy duże grafiki 970 × 600 z napisami na samym obrazie: okładka z hasłem i liczbą kolorowanek, ta sama strona przed i po pokolorowaniu oraz trzy strony książki. Pola tekstowe tych modułów w edytorze zostają puste, wklejasz tylko tekst alternatywny, który zawiera napisy z obrazu. Model obrazu rysuje jedno tło w temacie książki i koloruje jedną stronę (dwa płatne wywołania, z kontrolą tła przy `--qa`; `--plan` pokazuje koszt). Hasła pisze model tekstu, a rysuje je program i pilnuje, żeby były czytelne na telefonie. Hasła poprawisz w `aplus/texts.yaml`. Baner, którego nie da się zrobić, ma podany powód, a krok kończy się kodem 2. Książka zostaje przy swoim układzie, dopóki nie wybierzesz innego, a powrót do poprzedniego nie płaci drugi raz za grafiki z modelu. Gdy tło Ci się nie podoba, usuń `aplus/raw/background.png` i uruchom krok jeszcze raz.

Z `--feature-images` (albo `aplus.features.source: generated`) każda kolumna dostaje grafikę z modelu obrazu z jedną korzyścią: grube kontury dla małych rąk, druk jednostronny, spokojna chwila bez ekranu. Motywy są w profilu wieku (`aplus_features` w `config/ages.yaml`, 3–4 na wiek, każdy wiek ma własne), a model dostaje prawdziwą stronę książki jako wzór. Program dopisuje do promptu stałe zasady: same dłonie bez twarzy, bez napisów, klejony paperback bez spirali i perforacji. Motyw o druku jednostronnym wypada w książce dwustronnej, a gdy kolumna mówi o druku, nakładka pomija ten fakt. Grafiki kosztują jak zwykłe obrazy (liczą się do `--max-cost`) i są zapamiętywane, więc ponowne uruchomienie nie płaci drugi raz. Gdy obraz się nie uda, kolumna dostaje stronę książki z ostrzeżeniem.

Domyślnie każdą grafikę sprawdza model z wizją (`--qa/--no-qa`, `aplus.features.qa`). Widzi on obok siebie prawdziwą stronę i grafikę z modelu. Odrzuca napisy, twarze, inną stronę niż w książce, spiralę albo perforację i błędy wobec kryteriów motywu (`checks` w `ages.yaml`, np. czysty tył kartki i pisaki zamiast kredek w motywie o druku jednostronnym). Odrzucona grafika trafia do `aplus/rejected/` i powstaje od nowa, najwyżej `aplus.features.qa_max_retries` razy (domyślnie 2). Potem kolumna dostaje stronę książki. Grafiki zrobione wcześniej bez kontroli program sprawdza przy pierwszym uruchomieniu z `--qa`, bez rysowania ich od nowa, jeśli przejdą. Przy wgrywaniu tych grafik zaznacz w bibliotece grafik pole „AI-generated people”.

Jeśli grafika kolumny Ci się nie podoba, `--redo-feature 2` (albo `2,3`) zrobi nową. Stara trafia do `aplus/rejected/`, a aktualne grafiki pozostałych kolumn i ich wyniki kontroli zostają, nawet gdy podasz inną jakość. Gdy książka ma już grafiki z modelu, `--feature-images` nie jest potrzebne. Pozostałe opcje, np. `--config-file` z tabelą porównawczą, podaj jak poprzednio, bo od nich zależy, które strony są w kolumnach. Jeśli przez to nowej grafiki potrzebują też inne kolumny, program o tym ostrzega.

Tabela porównawcza bierze książki z sekcji `aplus.comparison` pliku parametrów, np. `comparison: [{asin: B0XXXXXXXX, book: ../output/swiateczne_kotki_…}]`.

### Wnętrze książki i tryb druku (FR-22)

`finalize` składa `interior.pdf`, gotowe wnętrze do wgrania w KDP: strony wstępne, potem kolorowanki. Domyślnie druk jest jednostronny: każda grafika stoi na prawej stronie z pustym tyłem, bo flamastry przebijają. `--double-sided` daje grafiki jedna po drugiej (mniej stron, cieńszy grzbiet i niższy koszt druku). Tryb wybierasz w `ideas`/`generate` albo zmieniasz później w `finalize`; zmiana liczby stron może zmienić margines od grzbietu, więc `finalize` obrabia wtedy strony ponownie i ostrzega, że okładkę trzeba zrobić od nowa. PDF powstaje tylko wtedy, gdy wszystkie strony są gotowe, i tylko dla książek ze stronami wstępnymi FR-23. `canva.md` zostaje jako ręczna droga.

Opis do KDP program składa sam do `description.html` (krok 1 i ponownie `finalize`): pogrubiony tytuł, hasło, akapit o zawartości, lista faktów z manifestu (liczba kolorowanek, druk, format, strony wstępne), korzyści i zdanie na koniec. Model pisze tylko treść, a w niej może wyróżniać słowa `<b>`, `<i>` i `<u>`. Plik wklejasz w pole opisu w KDP; limit 4000 znaków liczy też znaczniki.

```bash
uv run kdp-studio finalize output/<książka> [--single-sided|--double-sided]
```

### Rynek Amazona (FR-19)

Książka powstaje dla jednego rynku Amazona: `--market US|UK|CA|AU|DE|FR|ES|IT|NL|PL|SE|JP` w `ideas` albo `generate` (domyślnie `default_market: US` z `config/settings.yaml`). Od rynku zależą odmiana języka tytułu, opisu i słów kluczowych („Coloring Book” na US, „Colouring Book” na UK), napis strony „This book belongs to…” i dane cenowe (FR-16). Prompty obrazów i opisy scen zostają po angielsku. Słowa z innej odmiany angielskiego (np. „color” w książce na UK) program poprawia w metadanych sam i wypisuje ostrzeżenie. Lista rynków: `uv run kdp-studio profiles market`; dane rynków są w `config/markets.yaml`. Ta sama kolorowanka na inny rynek to osobna książka (katalog z przyrostkiem, np. `…_square_uk`).

```bash
uv run kdp-studio generate --theme "Dinozaury" --age przedszkole --style kawaii --format square --market UK
```

Napisy programu (strona FR-14, tytuł okładki) na rynkach US i UK używają czcionki Fredoka, a na pozostałych Baloo 2, która ma też polskie ą, ć, ę, ń, ś, ź, ż (`font` w `config/markets.yaml`). Przed pierwszym płatnym wywołaniem program sprawdza, czy czcionka ma wszystkie litery rynku i tytułu. Żadna z dołączonych czcionek nie ma znaków japońskich, więc na rynku JP strona „This book belongs to…” i okładka nie powstaną, dopóki w `assets/fonts/` nie będzie czcionki z tymi znakami.

### Chronione postacie i marki (FR-21)

Temat może zawierać chronioną nazwę („Lego”, „Barbie”, „Grinch na święta”, „Kubuś Puchatek”). Program traktuje ją wtedy tylko jako inspirację: książka powstaje dla tematu ogólnego (np. budowanie z klocków), a konsola o tym ostrzega. `--strict` zamienia to ostrzeżenie w błąd przed pierwszym płatnym wywołaniem.

Nazwy z `config/protected_names.yaml` oraz te, które model sam wskazał w temacie, nie mogą trafić do tytułu, podtytułu, opisu, słów kluczowych, scen ani promptów obrazu. Pilnuje tego kod: metadane z nazwą wracają raz do modelu z informacją, co poprawić, pomysł z nazwą weryfikacja odrzuca i zastępuje, a `images` nie zacznie rysować, jeśli nazwa jest w ręcznie poprawionym `ideas.json`. Nazwa w opisie bohatera (`--character`) albo we własnej scenie (`--scenes`) to błąd przed wywołaniem API. Dopasowanie jest bez wielkości liter i polskich znaków, tylko na całe słowa: „Lego” nie łapie „legowiska”, a samo „Kubuś” nie jest nazwą chronioną.

Prompty obrazu nowych książek kończą się `no logos, no brand marks`, a `--qa` odrzuca strony, które przypominają znaną postać, maskotkę, zabawkę albo logo (`protected_character`). Bez `--qa` tego nikt nie sprawdza, więc przy chronionej nazwie w temacie program je zaleca.

Lista nie jest pełna: brak nazwy na liście nie znaczy, że jest wolna. Program zmniejsza ryzyko, ale nie zastępuje porady prawnej; przed publikacją sprawdź tytuł, słowa kluczowe i okładkę (przypomina o tym podsumowanie i `canva.md`). Listę rozwijasz sam. Wpis może dostać sekcję `public_domain` dla postaci z domeny publicznej, tylko dla wybranych rynków i stylów, ze źródłem i datą sprawdzenia (wzór przy Kubusiu Puchatku w pliku). Imiona mogą wtedy stać tylko w tytułach stron, nigdy w metadanych ani w scenach.

### Koszt i limit (FR-10)

Program liczy koszt każdego wywołania API z tokenów zwracanych przez API i cennika `api_pricing` w `config/settings.yaml` (ceny przepisane ze strony OpenAI, z datą sprawdzenia). Gdy OpenAI zmieni ceny albo przełączysz model, zaktualizuj ten cennik: model bez ceny to błąd przed pierwszym wywołaniem. Koszt każdej strony, pomysłów i całej książki zapisuje się w `manifest.json` (`cost_usd`), a konsola pokazuje koszt stron, kroków i podsumowanie `generate`.

`--max-cost` (domyślnie `max_cost_usd: 5.00` z `settings.yaml`) to limit kosztu całej książki, razem z poprawkami: `images`, `belongs-to`, `cover` i `ideas --redo` liczą od kosztu, który książka już ma w `manifest.json` (`cost_usd`). Limit podany przy zakładaniu książki zapisuje się w jej manifeście i obowiązuje każdy następny krok, więc zmiana `settings.yaml` nie zmienia limitu istniejących książek. `--max-cost` przy kroku istniejącej książki zmienia jej limit na stałe (w UI pole „Limit kosztu” na stronie książki). Książka, która wydała już limit, nie zacznie kolejnego polecenia, dopóki go nie podniesiesz. Po jego przekroczeniu strony w toku się kończą, nowe nie startują, manifest dostaje status `budget_exceeded`, a program kończy się kodem 3. Brakujące strony dokończysz tak:

```bash
uv run kdp-studio images output/<książka> --max-cost 10
```

Zanim zapłacisz, sprawdź plan: `--plan` w `ideas` (nowa książka albo `--redo`), `images`, `belongs-to`, `front-matter`, `cover`, `aplus` i `market-copy` wypisuje, co krok zrobi (pomysły z weryfikacją, strony do wygenerowania i dlaczego, strony wstępne, części okładki, teksty i kolumny A+) i ile to może kosztować. Nie wywołuje API, nie potrzebuje klucza i nie zmienia żadnego pliku książki; robi te same kontrole co krok, więc błąd w opcjach widać od razu. Koszt ma dwie liczby: bez ponowień (każda grafika udaje się za pierwszym razem) i górną granicę z ponowieniami po odrzuceniu przez QA. Plan pokazuje też, ile książka już wydała, i ostrzega, gdy górna granica przekracza limit. `--json` daje ten sam plan jako JSON (dla UI).

```bash
uv run kdp-studio ideas --theme "Dinozaury" --age przedszkole --style kawaii --plan
uv run kdp-studio images output/<książka> --redo 7,12 --qa --plan
uv run kdp-studio cover output/<książka> --plan --json
```

To szacunek: tokeny jednego wywołania są w `cost_estimate` w `config/settings.yaml`, zmierzone na prawdziwych książkach (grafika `medium` ok. $0.045), a ceny z `api_pricing`. Po zmianie modelu albo cennika dostawcy zaktualizuj obie sekcje.

### Cena i tantiemy (FR-16)

`kdp-studio price` liczy z tabel KDP (`config/markets.yaml`) koszt druku, cenę minimalną i tantiemy, bez wywołań API. Działa przed generowaniem, żeby dobrać liczbę grafik, i dla gotowej książki:

```bash
uv run kdp-studio price --format square --pages 50 --market US,UK,DE,PL
uv run kdp-studio price output/<książka> --price 9.99
```

Dla każdego rynku program wypisuje koszt druku, cenę minimalną i tabelę tantiem dla kilku cen (`candidate_prices` rynku, ostatnia cena przed progiem 60%, cena progowa i `--price`). Ostrzega przed cenami tuż pod progiem i podaje, ile grafik zmieści się jeszcze bez wzrostu kosztu druku. Dla gotowej książki na rynku w USD dodaje, po ilu egzemplarzach zwróci się koszt generowania. Ceny są netto; na rynkach z VAT klient zapłaci więcej. `--price` poniżej ceny minimalnej albo powyżej maksymalnej to błąd. `finalize` (także na końcu `generate`) wypisuje jedną linię z ceną dla rynku książki.

Cena, którą pokazuje lista książek w przeglądarce, jest w `manifest.json` (sekcja `pricing`). Zapisują ją `finalize` i `price output/<książka>`, zawsze dla rynku książki. `price` z samymi innymi rynkami w `--market` nic nie zapisze, a `--price` służy tylko do sprawdzenia. Gdy na książce pracuje inne polecenie, `price` pokaże ceny i ostrzeże, że ich nie zapisał; uruchom je wtedy ponownie po jego zakończeniu.

To szacunek: wiążący jest [kalkulator KDP](https://kdp.amazon.com/en_US/royalty-calculator). Gdy dane cenowe są starsze niż `stale_after_days` (180 dni), program prosi o ich aktualizację.

### Opublikowana książka (FR-28)

Po publikacji w KDP zapisz ASIN książki (bez wywołań API):

```bash
uv run kdp-studio published output/<książka> --asin B0ABCDEFGH [--isbn 978-…] [--date 2026-12-01]
uv run kdp-studio published output/<książka> --remove
```

ASIN to 10 wielkich liter i cyfr; program sprawdza tylko postać, nie łączy się z Amazonem. ISBN jest opcjonalny (ISBN-13 albo ISBN-10, z łącznikami lub bez); program sprawdza cyfrę kontrolną i zapisuje go jako ISBN-13 bez łączników. Data publikacji to domyślnie dzisiejsza. Wpis trafia do `manifest.json` (sekcja `published`) razem z tytułem, podtytułem, liczbą stron i sumami `interior.pdf` i `cover.pdf`. Ponowne `published` poprawia wpis, np. dopisuje ISBN albo zapisuje nowo wgrane pliki; tytuł i podtytuł zostają.

Od tej chwili program pilnuje, żeby pliki nie rozjechały się z tym, co widzi kupujący:
- **tytuł i podtytuł** są zablokowane, bo KDP ich nie zmieni: każdy krok ostrzega, gdy różnią się w `ideas.json`, a UI nie pozwala ich zmienić;
- **nowa okładka** (`cover`) wymaga `--force` i nawet z nim musi mieć opublikowany tytuł, podtytuł i liczbę stron (grzbiet); po niej wgraj nowy `cover.pdf`;
- **zmiana druku** (`finalize --single-sided/--double-sided`) wymaga `--force`, bo zmienia liczbę stron, grzbiet i okładkę;
- **wnętrze:** `images --redo`, `ideas --redo` i `finalize` działają, ale przypominają o wgraniu nowego `interior.pdf`, gdy różni się od wgranego;
- `keywords`, `price`, `aplus` i opis działają jak przed publikacją.

W tabeli porównawczej A+ (`aplus.comparison`) wystarczy katalog opublikowanej książki; ASIN program bierze z jej manifestu.

### Kopia na inny rynek (FR-29)

Gotową książkę wydasz w innym języku bez płacenia drugi raz za grafiki:

```bash
uv run kdp-studio market-copy output/<książka> --market DE --plan   # co powstanie i koszt, bez API
uv run kdp-studio market-copy output/<książka> --market DE
```

Powstaje osobna książka w katalogu z przyrostkiem rynku (np. `…_de`), obok oryginału albo w `--output-dir`. Oryginał się nie zmienia.

- **Od nowa, jednym wywołaniem modelu tekstowego:** tytuł, podtytuł i 7 słów kluczowych napisane dla kupujących na nowym rynku (nie tłumaczenie). Opis KDP i teksty A+ są przetłumaczone.
- **Z oryginału, bez kosztu:** strony do kolorowania, grafiki stron wstępnych, okładki i A+. Program rysuje na nich od nowa tylko teksty w języku rynku, składa `interior.pdf` i liczy cenę.
- **Do uzupełnienia:** tabela porównawcza A+ (książki z nowego rynku).

Przed publikacją przeczytaj teksty: napisał je model. Kopia ma własny koszt, limit (`--max-cost`) i ASIN (`kdp-studio published`).

Rynek musi mieć inny język niż oryginał. Książkę z US KDP sprzedaje też w UK, Kanadzie i Australii, więc kopia na te rynki byłaby duplikatem i program ją odrzuca. Potrzebne są też znaki w czcionce i tłumaczenia stron wstępnych w `config/markets.yaml`. Kopia bez okładki albo A+, których nie udało się złożyć, kończy się kodem 2 i mówi, jak je dokończyć.

### Interfejs w przeglądarce (FR-25)

Interfejs w Streamlit jest w dodatku `ui`, który instalujesz osobno:

```bash
uv sync --extra ui
uv run kdp-studio ui                     # lista książek z output/
uv run kdp-studio ui --output-dir <katalog>   # lista książek z innego katalogu
uv run kdp-studio ui output/<książka>    # od razu otwarta książka
```

Przeglądarka otworzy się sama, a UI zamkniesz przez Ctrl+C w terminalu. Zamknięcie kończy też trwający krok. UI zrobi nową książkę od tematu do `interior.pdf` i okładki, pokazuje książki, składa je (`finalize`), liczy cenę, poprawia pomysły i opis oraz generuje ponownie wybrane strony i grafiki kolumn A+. Każdy krok, który wywołuje API i kosztuje, rusza dopiero po potwierdzeniu planu z kosztem.

Strona startowa to lista książek. Przy każdej widać profile, rynek, status, liczbę stron gotowych, surowych, czekających i nieudanych, koszt z limitem, okładkę, A+, długość opisu, cenę i datę zmiany. Listę posortujesz według daty zmiany, tematu albo kosztu i przefiltrujesz po statusie oraz po publikacji (opublikowane albo w przygotowaniu); opublikowana książka ma znacznik „w sprzedaży” z ASIN-em. Książka z uszkodzonym manifestem jest na końcu listy z opisem błędu.

Kliknięcie tematu otwiera stronę książki, która pokazuje:
- strony z pomysłem, statusem, liczbą prób i wynikiem QA, a przed obróbką surowe grafiki;
- strony wstępne i okładkę z symulacją druku;
- tytuł, podtytuł, słowa kluczowe i opis do KDP z liczbą znaków, z przyciskami kopiowania;
- podgląd A+ Content z przyciskami „Kopiuj” i `canva.md`;
- ostrzeżenia z manifestu i ostatnie zdarzenia z `kdp-studio.log`.

Na stronie książki są też dwie karty z akcjami:
- **Składanie** robi to samo co `kdp-studio finalize`, z wyborem druku jedno- albo dwustronnego. Postęp i wynik widać nad kartami, także po odświeżeniu strony. „Stop” przerywa krok: zrobione strony zostają, a następne składanie zrobi resztę. Gdy na książce trwa inny krok, przycisk jest nieaktywny.
- **Cena** pokazuje to samo co `kdp-studio price`: koszt druku, cenę minimalną i tantiemy na wybranych rynkach. Możesz też wpisać własną cenę.

**Nowa książka:** link „Nowa książka” na liście otwiera formularz: temat, wiek, styl i format (z opisami profili), liczba stron, rynek, druk, limit kosztu, strony wstępne, właściciel praw i okładka. Wartości startowe są z `config/settings.yaml`. „Sprawdź i pokaż plan” robi te same kontrole co `kdp-studio ideas` i pokazuje błędy przy polach, a potem plan z kosztem. „Potwierdź” zapisuje parametry w `ksiazki/<katalog książki>.yaml` (ten sam plik przyjmie `--config-file` w CLI) i wymyśla pomysły. Dalej prowadzi kreator nad kartami książki: grafiki, strony wstępne, składanie i okładka, każdy krok po planie z kosztem. Po każdym kroku wybierasz „Popraw” (karta z poprawkami), „Powtórz” (cały krok albo wybrane strony) albo „Dalej”. Książka otwarta później wraca do pierwszego niedokończonego kroku. Wszystko naraz (`generate`) zostaje w CLI.

Strony do ponownego wygenerowania zaznaczysz w galerii (pole „Wygeneruj ponownie”), a grafiki kolumn A+ na karcie A+ Content. Nad galerią pojawi się wtedy ramka z opcjami QA i jakości. „Pokaż plan i koszt” pokazuje, co powstanie, szacowany koszt oraz wydatki i limit książki, nic jeszcze nie płacąc. Krok rusza dopiero po „Potwierdź”, tak jak `kdp-studio images --redo …` albo `kdp-studio aplus --redo-feature …`. Próby odrzucone przez QA i odłożone grafiki kolumn widać pod każdą stroną i kolumną.

**Opublikowana książka:** przycisk „Opublikowano” w nagłówku książki otwiera formularz z ASIN-em, ISBN-em i datą (jak `kdp-studio published`). Potem nagłówek pokazuje „w sprzedaży” z linkiem do strony produktu oraz przyciski „Popraw” i „Cofnij oznaczenie”. Tytuł i podtytuł w formularzu metadanych są wtedy tylko do odczytu, a składanie z innym drukiem i nowa okładka wymagają zaznaczenia „Zmieniam mimo publikacji”. Tabela porównawcza A+ to wybór z opublikowanych książek, bez wpisywania ASIN-ów.

**Kopia na inny rynek:** przycisk w nagłówku gotowej książki robi to samo co `kdp-studio market-copy`: wybierasz rynek, oglądasz plan z kosztem i potwierdzasz. Po zakończeniu otworzy się strona kopii.

Do listy wraca link „Wszystkie książki”. Inną książkę otworzysz też z pola po lewej albo w adresie: `/ksiazka?book=<nazwa katalogu>`. UI działa tylko na Twoim komputerze (`127.0.0.1`) i nie wysyła statystyk do twórców Streamlita. Samo `uv sync`, bez `--extra ui`, usuwa dodatek. Plan kolejnych etapów jest w [`docs/ui.md`](docs/ui.md).

### Postęp, czasy i logi (NFR-09)

W terminalu kroki `images` i `finalize` pokazują pasek postępu z czasem do końca. Każdy krok kończy się linią `Czas kroku (…)`, a `generate` podsumowuje czasy wszystkich kroków i całości, np. `Czas: pomysły 48 s, grafiki 6 min 12 s, obróbka 2 min 05 s; razem 9 min 07 s.`

Szczegóły trafiają do `kdp-studio.log` w katalogu książki: jeden obiekt JSON w wierszu, dopisywany przez każdy krok (początek i koniec kroku z czasem, każda strona z czasem, tokenami i błędem, odrzucenia QA, ostrzeżenia). Z `--log-level debug` (albo `log_level: debug` w `settings.yaml`) log zapisuje też każde wywołanie API z czasem, tokenami i promptem grafiki. Przykład, czasy obróbki stron:

```bash
jq -r 'select(.event == "page_final") | "\(.name) \(.duration_s) s"' output/<książka>/kdp-studio.log
```

Z flagą `--qa` (albo `qa: true` w `settings.yaml`) każda gotowa strona przechodzi kontrolę jakości modelem z wizją (FR-07): panele lub kolaż, cieniowanie, tekst, otwarte kontury, poziom szczegółów niezgodny z wiekiem, scena niezgodna z opisem oraz temat, którego nie widać w samym czarno-białym rysunku (np. zimowy brzeg, który bez kolorów może być letnią plażą). Odrzucona strona trafia do `rejected/page_XX_tryN.png` (powód jest w `manifest.json`) i jest generowana ponownie z tego samego pomysłu, najwyżej 2 razy (`qa_max_retries`). Gdy to nie pomoże, strona bierze zapasowy pomysł, łącznie najwyżej 2 pomysły na stronę (`qa_max_ideas`). Ocena jednej strony to ok. 3,6 tys. tokenów wejścia modelu tekstowego.

Dostępne profile wieku, stylu i formatu wypisuje `uv run kdp-studio profiles` (albo `profiles age`, `profiles style`, `profiles format`). Profile są w katalogu `config/`, a model i inne ustawienia w `config/settings.yaml`.

## Testy i scenariusze użycia (NFR-14)

```bash
uv run pytest                           # wszystkie testy razem ze scenariuszami, bez sieci i przeglądarki
uv run pytest tests/scenariusze         # same scenariusze i testy ich tagów
uv run pytest -m "FR-17 and not ui"     # scenariusze jednego wymagania
uv run --extra ui pytest tests/test_ui_book_page.py tests/test_ui_books_page.py tests/test_ui_step_panel.py   # strony UI (FR-25); bez dodatku ui te testy się pomijają
uv run --extra ui --group ui-test pytest -m ui   # scenariusze przez UI w Chrome bez okna
```

Główne ścieżki użytkownika są zapisane po polsku w Gherkinie, w plikach [`docs/scenariusze/*.feature`](docs/scenariusze/README.md). `pytest-bdd` uruchamia je przez CLI, scenariusze z tagiem `@uslugi` także bezpośrednio przez usługi (`services/`, D11), a scenariusze z tagiem `@ui` przez prawdziwe `kdp-studio ui` w Chrome (Selenium). Te ostatnie biegną osobno i potrzebują zainstalowanego Chrome, a po błędzie zostawiają log UI i zrzut strony w `ui-artifacts/`. Dostawcy są fałszywi, więc testy nic nie kosztują. Scenariusz z tagiem `@planowane` opisuje wymaganie, którego jeszcze nie ma w programie, i jest w wyniku jako `XFAIL`. Jak dopisać scenariusz, kroki i sterownik, opisuje [`docs/scenariusze/README.md`](docs/scenariusze/README.md).

## Kontrola przed commitem (NFR-13)

```bash
uv run pre-commit install           # raz na klon repozytorium
uv run pre-commit run --all-files   # ręcznie, na całym repozytorium
```

Przed każdym commitem [pre-commit](https://pre-commit.com/) sprawdza, czy `uv.lock` zgadza się z `pyproject.toml`, i uruchamia `ruff check --fix`, `ruff format` i `mypy`, każde tylko wtedy, gdy commit zmienia pliki, których dotyczy. Gdy ruff coś poprawi, commit się zatrzymuje: obejrzyj poprawki, dodaj je przez `git add` i zrób commit jeszcze raz. `mypy` sprawdza też `ui/` i sterownik Selenium, więc jego hook doinstalowuje dodatek `ui` i grupę `ui-test` (ręcznie: `uv run --extra ui --group ui-test mypy`). Wersje narzędzi pochodzą z `uv.lock`, tak jak w CI. Testów hooki nie uruchamiają, robi to CI.
