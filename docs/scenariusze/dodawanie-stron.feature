# language: pl
@FR-32 @FR-25 @cli @uslugi @ui
Funkcja: Dodawanie stron
  Po obejrzeniu grafik można dopisać strony na końcu książki. Płaci się tylko za nowe grafiki
  i, gdy zapas pomysłów nie wystarczy, za nowe pomysły. Stare strony zostają bez zmian.

  Scenariusz: Nowe strony z zapasu pomysłów nic nie kosztują
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz zapas książki ma 5 dodatkowych pomysłów
    Kiedy dodaję 2 strony
    Wtedy wynik to „gotowe”
    Oraz książka ma 26 grafik, z czego 2 ostatnie czekają na grafikę
    Oraz poprawka nic nie kosztowała

  Scenariusz: Brakujące pomysły wymyśla model, a grafiki robi zwykły krok
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy dodaję 8 stron
    Wtedy wynik to „gotowe”
    Oraz książka ma 32 grafiki, z czego 8 ostatnich czeka na grafikę
    Kiedy kończę książkę z nowymi stronami
    Wtedy wynik to „gotowe”
    Oraz wszystkie 32 strony są gotowe

  Scenariusz: Opublikowanej książce nie można dodać stron
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka jest opublikowana z ASIN B0TEST0001
    Kiedy dodaję 2 strony
    Wtedy wynik to „błąd danych”
    Oraz książka jest bez zmian, a próba nic nie kosztowała

  Scenariusz: Przejścia przez 100 grafik jeszcze nie ma
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy dodaję 80 stron
    Wtedy wynik to „błąd danych”
    Oraz książka jest bez zmian, a próba nic nie kosztowała
