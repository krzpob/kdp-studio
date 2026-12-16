# language: pl
@FR-26 @FR-17 @FR-25 @cli @ui
Funkcja: Książka z własnych scen
  Autor opowiadań sam opisuje sceny. Program ich nie wymyśla: tłumaczy je do promptów
  i rysuje po jednej na stronę, w kolejności z pliku.

  Scenariusz: Książka ma moje sceny w mojej kolejności
    Kiedy tworzę książkę „Przygody liska” z 24 własnych scen
    Wtedy wynik to „gotowe”
    Oraz wszystkie 24 strony są gotowe
    Oraz każda strona pokazuje kolejną własną scenę
