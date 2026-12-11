# language: pl
@FR-15 @FR-24 @FR-25 @cli @uslugi @ui
Funkcja: Okładka i A+ Content
  Gotowa książka dostaje okładkę z wybraną stroną na przodzie i moduły A+,
  których teksty można poprawić bez płacenia za nowe.

  Scenariusz: Okładka bez koloru z wybraną stroną na przodzie
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy robię okładkę bez koloru z przodem ze strony 5
    Wtedy wynik to „gotowe”
    Oraz okładka ma na przodzie stronę 5
    Oraz okładka ma miniaturkę z wyników wyszukiwania szerokości 160 px
    Oraz poprawka nic nie kosztowała

  Scenariusz: Poprawiony tekst A+ zostaje, gdy A+ powstaje jeszcze raz
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka ma okładkę i A+ Content
    Kiedy zmieniam nagłówek A+ na „Dinosaurs for Little Hands”
    Oraz robię A+ Content jeszcze raz
    Wtedy wynik to „gotowe”
    Oraz A+ Content ma nagłówek „Dinosaurs for Little Hands”
    Oraz poprawka nic nie kosztowała
