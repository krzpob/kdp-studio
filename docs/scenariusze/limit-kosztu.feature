# language: pl
@FR-10 @FR-25 @cli @uslugi @ui
Funkcja: Limit kosztu książki
  Po przekroczeniu limitu program nie zaczyna nowych stron, a to, co już powstało, zostaje.

  Scenariusz: Limit zatrzymuje generowanie grafik
    Kiedy tworzę książkę „Dinozaury” z 24 grafikami i limitem 0.05 USD
    Wtedy wynik to „przekroczony limit kosztu”
    Oraz książka ma zapisane zatrzymanie na limicie kosztu
    Oraz część stron ma grafikę, a reszta na nią czeka
    Oraz nie ma pliku wnętrza
