# language: pl
@FR-27 @FR-04 @FR-25 @cli @ui
Funkcja: Książka z bohaterem
  Użytkownik opisuje bohatera. Wygląd jest taki sam w opisie każdej grafiki, a imię zna tylko
  model, który wymyśla sceny, bo model obrazu mógłby napisać je na stronie.

  Scenariusz: Każda grafika ma wygląd bohatera, ale nie jego imię
    Kiedy tworzę książkę „Przygody w lesie” z 24 grafikami i bohaterem o imieniu „Feliks”
    Wtedy wynik to „gotowe”
    Oraz wszystkie 24 strony są gotowe
    Oraz opis każdej grafiki podaje wygląd bohatera
    Oraz opis żadnej grafiki nie zawiera imienia „Feliks”
