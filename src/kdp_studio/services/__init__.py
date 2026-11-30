"""Usługi aplikacji (D11): porty wejściowe, które wołają CLI i UI (FR-25).

Usługa dostaje żądanie (częściowe wejście od adaptera) i port `Progress`, a zwraca wynik albo
rzuca wyjątek z `errors`. Nie wypisuje nic na konsolę i nie zna kodów wyjścia: to sprawa
adaptera. Pilnuje tego `tests/test_architecture.py`.
"""
