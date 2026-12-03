# language: pl
@FR-17 @FR-03 @cli
Funkcja: Poprawki pomysłów i opisu
  Pomysł strony i opis książki można poprawić bez płacenia za całą książkę.

  @uslugi @ui
  Scenariusz: Przed wymianą pomysłu widzę plan i szacowany koszt
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy sprawdzam plan wymiany pomysłu strony 7
    Wtedy plan wymienia pomysł strony 7
    Oraz plan szacuje koszt samych wywołań modelu tekstowego
    Oraz książka jest bez zmian, a próba nic nie kosztowała

  @uslugi @ui
  Scenariusz: Nowy pomysł strony daje jej nową grafikę, reszta zostaje
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy wymieniam pomysł strony 7
    Oraz generuję ponownie stronę 7
    Oraz składam książkę
    Wtedy wynik to „gotowe”
    Oraz strona 7 ma nową grafikę z nowego pomysłu
    Oraz pozostałe strony są bez zmian

  @uslugi @ui
  Scenariusz: Poprawiony tytuł trafia do opisu KDP bez kosztów
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy zmieniam tytuł książki na „Wesołe dinozaury”
    Oraz składam książkę
    Wtedy wynik to „gotowe”
    Oraz opis KDP zaczyna się od tytułu „Wesołe dinozaury”
    Oraz poprawka nic nie kosztowała
