# language: pl
@FR-21 @cli
Funkcja: Chroniona nazwa w temacie
  Cudzy znak towarowy w temacie grozi zdjęciem książki z KDP. W trybie ścisłym
  program zatrzymuje się, zanim cokolwiek kosztuje.

  Scenariusz: Tryb ścisły odrzuca temat z chronioną nazwą
    Kiedy tworzę książkę „Lego” z 24 grafikami w trybie ścisłym
    Wtedy wynik to „błąd danych”
    Oraz komunikat wymienia „LEGO”
    Oraz nie było żadnych wywołań API
    Oraz książka nie powstała
