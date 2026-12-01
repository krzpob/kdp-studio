# language: pl
@FR-17 @FR-10 @cli @uslugi @ui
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
