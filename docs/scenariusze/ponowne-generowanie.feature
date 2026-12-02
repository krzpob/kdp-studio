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

  @uslugi @ui
  Scenariusz: Przed płatnym krokiem widzę plan i szacowany koszt
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy sprawdzam plan ponownego generowania stron 7 i 12
    Wtedy plan wymienia strony 7 i 12
    Oraz plan szacuje koszt na dwie grafiki
    Oraz książka jest bez zmian, a próba nic nie kosztowała

  Scenariusz: Nieznana strona niczego nie generuje
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy próbuję wygenerować ponownie stronę 99
    Wtedy wynik to „błąd danych”
    Oraz komunikat wymienia „99”
    Oraz książka jest bez zmian, a próba nic nie kosztowała
