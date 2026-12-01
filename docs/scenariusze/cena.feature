# language: pl
@FR-16 @cli @uslugi
Funkcja: Cena książki
  Przed publikacją użytkownik sprawdza, ile kosztuje druk i jaką najniższą cenę przyjmie KDP.

  @ui
  Scenariusz: Sprawdzam cenę gotowej książki w USA
    Zakładając, że mam gotową książkę z 24 grafikami
    Kiedy sprawdzam cenę książki na rynku US
    Wtedy koszt druku to 2.84 USD
    Oraz cena minimalna to 5.68 USD
    Oraz sprawdzenie nic nie kosztowało

  Scenariusz: Sprawdzona cena zostaje w książce, która jej nie miała
    Zakładając, że mam gotową książkę z 24 grafikami
    Oraz książka nie ma zapisanej ceny
    Kiedy sprawdzam cenę książki na rynku US
    Wtedy książka ma zapisaną cenę minimalną 5.68 USD
    Oraz sprawdzenie nic nie kosztowało
