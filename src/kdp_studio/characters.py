"""FR-27: bohaterowie książki i pilnowanie, żeby imię nie trafiło do promptu obrazu.

Opis bohatera ma dwie warstwy. Wygląd (`look`) jest w każdym prompcie obrazu, a imię
i charakter dostaje tylko model tekstowy, bo model obrazu mógłby napisać imię na stronie.
W scenach bohatera zastępuje odnośnik z wyglądu, np. „the small ginger kitten”.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence

from kdp_studio.models import Character

# Dalej opis wyglądu wymienia już strój i znaki szczególne, odnośnik ich nie potrzebuje.
_DETAILS = re.compile(r"[,;:.(]|\s(?:with|wearing|who|whose)\s", re.IGNORECASE)
_ARTICLE = re.compile(r"^(?:a|an|the)\s+", re.IGNORECASE)


def fold(text: str) -> str:
    """Bez polskich i innych znaków diakrytycznych, wielkość liter bez zmian (Żabek → Zabek)."""
    plain = unicodedata.normalize("NFKD", text.replace("ł", "l").replace("Ł", "L"))
    return "".join(c for c in plain if not unicodedata.combining(c))


def _key(text: str) -> str:
    return " ".join(fold(text).casefold().split())


def cast_ids(characters: Sequence[Character]) -> list[str]:
    """Nazwy bohaterów w `cast` scen: imię albo „character 2”, gdy imienia nie podano."""
    return [c.name or f"character {i}" for i, c in enumerate(characters, start=1)]


def subjects(characters: Sequence[Character]) -> list[str]:
    """Krótkie nazwy z wyglądu, bez przedimka: „small ginger kitten”. Gdy dwie są takie same,
    każda z nich to cały opis wyglądu, żeby dało się odróżnić bohaterów."""
    looks = [_ARTICLE.sub("", c.look).rstrip(" .") for c in characters]
    short = [_DETAILS.split(look, maxsplit=1)[0].strip() or look for look in looks]
    counts = Counter(_key(s) for s in short)
    return [s if counts[_key(s)] == 1 else look for s, look in zip(short, looks, strict=True)]


def references(characters: Sequence[Character]) -> list[str]:
    """Czym scena nazywa bohatera zamiast imienia, np. „the small ginger kitten”."""
    return [f"the {subject}" for subject in subjects(characters)]


def canonical(characters: Sequence[Character], names: Iterable[str]) -> tuple[list[str], list[str]]:
    """Nazwy z `cast` w pisowni książki, bez powtórzeń, i te, których książka nie zna."""
    known = {_key(cast_id): cast_id for cast_id in cast_ids(characters)}
    found: list[str] = []
    unknown: list[str] = []
    for name in names:
        match = known.get(_key(name))
        if match is None:
            unknown.append(name)
        elif match not in found:
            found.append(match)
    return found, unknown


def scene_cast(characters: Sequence[Character], names: Iterable[str]) -> list[str] | None:
    """`cast` sceny z odpowiedzi modelu. None, gdy książka nie ma bohaterów; obce nazwy
    (np. postacie drugoplanowe) odpadają."""
    return canonical(characters, names)[0] if characters else None


def _name_pattern(name: str) -> re.Pattern[str]:
    spellings = dict.fromkeys((name, fold(name)))
    options = "|".join(r"\s+".join(map(re.escape, s.split())) for s in spellings)
    return re.compile(rf"(?<!\w)(?:{options})(?!\w)", re.IGNORECASE)


def _is_name(text: str, name: str) -> bool:
    """Imię bywa też zwykłym słowem (Cookie, Star). „a cookie” małą literą to nie bohater,
    chyba że użytkownik sam zapisał imię małą literą."""
    return text == name or not text[0].islower()


def mentions(text: str, name: str) -> bool:
    return any(_is_name(m.group(0), name) for m in _name_pattern(name).finditer(text))


def without_names(text: str, characters: Sequence[Character]) -> str:
    """Tekst do promptu obrazu: odnośniki zamiast imion bohaterów.

    Generator dostaje zakaz imion w scenach, ale model może go złamać, a sceny w `ideas.json`
    edytuje też użytkownik. Wywołuj przed zmianą tekstu na małe litery (patrz `_is_name`).
    """
    pairs = sorted(
        zip(cast_ids(characters), references(characters), strict=True),
        key=lambda pair: -len(pair[0]),  # „Luna Mała” przed „Luna”
    )
    for name, reference in pairs:

        def replace(match: re.Match[str], name: str = name, reference: str = reference) -> str:
            return reference if _is_name(match.group(0), name) else match.group(0)

        text = _name_pattern(name).sub(replace, text)
    return text


def image_anchors(anchors: Iterable[str], characters: Sequence[Character]) -> list[str]:
    """Motywy tematu do promptu obrazu, bez tych z imieniem. Są zapisane małymi literami,
    więc tu wielkość liter nie ma znaczenia."""
    patterns = [_name_pattern(cast_id) for cast_id in cast_ids(characters)]
    return [a for a in anchors if not any(p.search(a) for p in patterns)]
