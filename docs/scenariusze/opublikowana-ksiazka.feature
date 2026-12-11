# language: pl
@FR-28 @FR-25 @cli @uslugi @ui
Funkcja: Opublikowana książka
  Po publikacji w KDP tytuł, podtytuł i okładka są już u Amazona. Program zapisuje ASIN
  i pilnuje, żeby pliki książki nie rozjechały się z tym, co widzi kupujący.

  Scenariusz: Oznaczam gotową książkę jako opublikowaną
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka ma okładkę
    Kiedy oznaczam książkę jako opublikowaną z ASIN B0TEST0001
    Wtedy wynik to „gotowe”
    Oraz książka jest w sprzedaży z ASIN B0TEST0001
    Oraz poprawka nic nie kosztowała

  Scenariusz: Nowa okładka opublikowanej książki wymaga potwierdzenia
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka ma okładkę
    Oraz książka jest opublikowana z ASIN B0TEST0001
    Kiedy robię okładkę bez koloru z przodem ze strony 5
    Wtedy wynik to „błąd danych”
    Oraz okładka ma na przodzie stronę 1
    Oraz poprawka nic nie kosztowała

  Scenariusz: Potwierdzona nowa okładka opublikowanej książki
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka ma okładkę
    Oraz książka jest opublikowana z ASIN B0TEST0001
    Kiedy mimo publikacji robię okładkę bez koloru z przodem ze strony 5
    Wtedy wynik to „gotowe”
    Oraz okładka ma na przodzie stronę 5
    Oraz poprawka nic nie kosztowała

  Scenariusz: Słowa kluczowe opublikowanej książki można zmienić
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka jest opublikowana z ASIN B0TEST0001
    Kiedy proszę o nowe słowa kluczowe
    Wtedy wynik to „gotowe”
    Oraz książka ma nowe słowa kluczowe
