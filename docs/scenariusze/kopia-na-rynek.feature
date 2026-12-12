# language: pl
@FR-29 @FR-25 @cli @uslugi @ui
Funkcja: Kopia książki na inny rynek
  Gotową książkę można wydać w innym języku bez płacenia drugi raz za grafiki. Tytuł i słowa
  kluczowe powstają od nowa dla kupujących na nowym rynku, a opis i teksty A+ są przetłumaczone.

  Scenariusz: Niemiecka kopia książki z rynku US
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka ma okładkę i A+ Content
    Kiedy robię kopię książki na rynek DE
    Wtedy wynik to „gotowe”
    Oraz kopia ma te same strony co oryginał
    Oraz kopia ma tytuł „Dinos zum Ausmalen” i taki sam początek opisu KDP
    Oraz kopia ma okładkę z tą samą stroną na przodzie
    Oraz nagłówek A+ kopii to „Dinosaurier ausmalen”
    Oraz kopia kosztowała jedno wywołanie modelu
    Oraz oryginał jest bez zmian

  Scenariusz: Kopia na rynek z tym samym językiem byłaby duplikatem
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy robię kopię książki na rynek UK
    Wtedy wynik to „błąd danych”
    Oraz kopia nie powstała
    Oraz książka jest bez zmian, a próba nic nie kosztowała
