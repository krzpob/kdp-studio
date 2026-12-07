# language: pl
@FR-10 @FR-25 @cli @uslugi @ui
Funkcja: Limit kosztu książki
  Po przekroczeniu limitu program nie zaczyna nowych stron, a to, co już powstało, zostaje.
  Limit należy do książki: podany przy zakładaniu obowiązuje każdy następny krok, a nowy
  limit podany przy kroku albo w UI zostaje jej limitem.

  Scenariusz: Limit zatrzymuje generowanie grafik
    Kiedy tworzę książkę „Dinozaury” z 24 grafikami i limitem 0.05 USD
    Wtedy wynik to „przekroczony limit kosztu”
    Oraz książka ma zapisane zatrzymanie na limicie kosztu
    Oraz część stron ma grafikę, a reszta na nią czeka
    Oraz nie ma pliku wnętrza

  Scenariusz: Limit podany przy zakładaniu obowiązuje w kolejnych krokach
    Zakładając, że mam gotową książkę z 24 grafikami i limitem 7 USD
    Kiedy sprawdzam plan ponownego generowania stron 7
    Wtedy plan liczy limit książki 7 USD

  Scenariusz: Nowy limit książki obowiązuje następne kroki
    Zakładając, że mam gotową książkę z 24 grafikami i limitem 7 USD
    Kiedy zmieniam limit książki na 9 USD
    Oraz sprawdzam plan ponownego generowania stron 7
    Wtedy plan liczy limit książki 9 USD
