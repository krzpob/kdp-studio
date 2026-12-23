"""FR-20: plik parametrów książki (`--config-file`) i scalanie źródeł parametrów.

Jeden schemat (`BookInput`) opisuje plik i sekcję `input` w `manifest.json`. Klucze to nazwy
flag `generate` bez `--`, z podkreśleniem zamiast myślnika. Strony wstępne, strona FR-14
i okładka mają własne sekcje, bo `qa`, `image_quality` i `max_cost` znaczą tam co innego niż
dla stron. Pierwszeństwo: flaga > plik > `settings.yaml` > wartość domyślna w kodzie.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from kdp_studio.config import (
    MAX_CONCURRENCY,
    TAGLINE_MAX_CHARS,
    AplusComparisonBook,
    AplusLayout,
    AppConfig,
    BadgeCornerChoice,
    BadgeFillChoice,
    BadgeLabel,
    BadgeShapeChoice,
    ColorChoice,
    CopyrightVariant,
    FirstPage,
    ImageQuality,
    LogLevel,
    SubtitleMode,
    TitleColorChoice,
    TitleStyle,
)
from kdp_studio.models import Character, UserScene

DEFAULT_FORMAT = "letter"
DEFAULT_PAGES = 30
DEFAULT_OUTPUT_DIR = "output"
# Klucze opisujące książkę: w krokach z katalogiem muszą się zgadzać z manifestem.
BOOK_KEYS = ("theme", "age", "style", "format", "pages", "market", "scenes", "characters")
# Flagi, których nazwa różni się od klucza (powtarzana `--character` to lista `characters`).
FLAG_NAMES = {"characters": "--character"}
CHARACTER_YAML = (".yaml", ".yml", ".json")  # inne pliki bohatera to tekst z nagłówkami
# Pola `input` w manifeście, których nie ma w pliku parametrów.
MANIFEST_ONLY_KEYS = (
    "front_matter_pages",
    "config_file",
    "overrides",
    "logo_constraints",
    "section_limits",
    "pages_before_added",
)


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SectionInput(_Input):
    """Ustawienia kroku z modelem obrazu: polecenie `front-matter` albo `belongs-to`."""

    enabled: bool | None = None  # krok w generate (--front-matter, --belongs-to-page)
    qa: bool | None = None
    image_quality: ImageQuality | None = None
    max_cost: Annotated[float, Field(gt=0)] | None = None


class CoverInput(_Input):
    """Sekcja `cover`: `enabled` to `generate --cover`, reszta to flagi polecenia `cover`.
    `page` i `thumbnails` czyta tylko polecenie `cover` (generate wybiera strony modelem)."""

    enabled: bool | None = None
    page: str | int | None = None  # 7, 07 albo page_07
    thumbnails: list[str | int] | None = None
    template: str | None = None
    color: bool | None = None
    select_pages: bool | None = None
    back_text: bool | None = None
    spine_band: bool | None = None
    title_color: TitleColorChoice | None = None  # palette, config (#135) albo kolor
    title_halo: bool | None = None  # biała otoczka liter tytułu
    title_style: TitleStyle | None = None  # #159: wyróżnienie frazy rodzaju książki
    tagline: Annotated[str, Field(max_length=TAGLINE_MAX_CHARS)] | None = None
    # FR-31: podtytuł albo plakietka z wiekiem; zmiana samych napisów okładki składa ją
    # z zapisanych grafik modelu, chyba że `new_images` (--new-images)
    subtitle_mode: SubtitleMode | None = None
    badge_label: BadgeLabel | None = None
    badge_shape: BadgeShapeChoice | None = None
    badge_corner: BadgeCornerChoice | None = None
    badge_fill: BadgeFillChoice | None = None  # auto albo kolor
    badge_text: ColorChoice | None = None
    new_images: bool | None = None
    qa: bool | None = None
    image_quality: ImageQuality | None = None
    max_cost: Annotated[float, Field(gt=0)] | None = None


class AplusBookInput(_Input):
    """Sekcja `aplus` (FR-24): opcje polecenia `aplus` i książki do tabeli porównawczej."""

    layout: AplusLayout | None = None  # bez wyboru: układ z manifestu, potem aplus.layout
    color_page: bool | None = None
    feature_images: bool | None = None  # kolumny z grafikami z modelu (aplus.features.source)
    qa: bool | None = None  # kontrola grafik kolumn z modelu (aplus.features.qa)
    image_quality: ImageQuality | None = None
    max_cost: Annotated[float, Field(gt=0)] | None = None
    comparison: list[AplusComparisonBook] | None = None  # 2–6 książek z własnego konta


class BookInput(_Input):
    """Parametry książki i uruchomienia; None znaczy „nie podano”."""

    theme: str | None = None
    age: str | None = None
    style: str | None = None
    format: str | None = None
    pages: int | None = None
    market: str | None = None  # FR-19
    # FR-26: w pliku parametrów także ścieżka do pliku scen; po wczytaniu zawsze lista.
    scenes: list[UserScene] | None = None
    # FR-27: w pliku parametrów także `file: ścieżka`; po wczytaniu zawsze opisy.
    characters: list[Character] | None = None
    strict: bool | None = None
    output_dir: str | None = None
    single_sided: bool | None = None  # FR-22
    review_ideas: bool | None = None
    qa: bool | None = None
    image_provider: str | None = None
    image_quality: ImageQuality | None = None
    concurrency: Annotated[int, Field(ge=1, le=MAX_CONCURRENCY)] | None = None
    max_cost: Annotated[float, Field(gt=0)] | None = None
    log_level: LogLevel | None = None
    # FR-23
    first_page: FirstPage | None = None
    instructions: bool | None = None
    copyright: CopyrightVariant | None = None
    copyright_owner: str | None = None
    front_matter: SectionInput | None = None
    belongs_to: SectionInput | None = None
    cover: CoverInput | None = None
    aplus: AplusBookInput | None = None  # FR-24

    @field_validator("cover", mode="before")
    @classmethod
    def _cover_shorthand(cls, value: Any) -> Any:
        """`cover: true` znaczy `cover: {enabled: true}`."""
        return {"enabled": value} if isinstance(value, bool) else value


class ConfigFileInfo(_Input):
    path: str
    sha256: str


class BookInputError(Exception):
    """Zły plik parametrów książki albo niezgodność z manifestem (kod 1)."""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("\n".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class LoadedFile:
    path: Path
    sha256: str
    input: BookInput

    @property
    def label(self) -> str:
        return self.path.name

    def info(self) -> ConfigFileInfo:
        return ConfigFileInfo(path=str(self.path), sha256=self.sha256)


def _message(error: Any) -> str:
    """Komunikat walidacji po polsku dla najczęstszych błędów, inaczej tekst Pydantic."""
    kind = error["type"]
    ctx = error.get("ctx") or {}
    if kind == "missing":
        return "brak wymaganego pola"
    if kind == "string_too_short":
        return "nie może być puste"
    if kind == "extra_forbidden":
        return "nieznany klucz (literówka?)"
    if kind == "literal_error":
        return f"dozwolone {ctx.get('expected', '')} (podano {error['input']!r})"
    if kind in ("bool_type", "bool_parsing"):
        return f"oczekiwano true albo false (podano {error['input']!r})"
    if kind in ("int_type", "int_parsing", "int_from_float"):
        return f"oczekiwano liczby całkowitej (podano {error['input']!r})"
    if kind in ("float_type", "float_parsing"):
        return f"oczekiwano liczby (podano {error['input']!r})"
    if kind in ("string_type", "list_type", "model_type", "dict_type"):
        return f"zły typ wartości (podano {error['input']!r})"
    if kind in ("greater_than", "greater_than_equal", "less_than", "less_than_equal"):
        limits = {
            "greater_than": "większa niż",
            "greater_than_equal": "co najmniej",
            "less_than": "mniejsza niż",
            "less_than_equal": "najwyżej",
        }
        bound = next(iter(ctx.values()), "")
        return f"wartość musi być {limits[kind]} {bound} (podano {error['input']!r})"
    return str(error["msg"])


def _loc(loc: tuple[int | str, ...]) -> str:
    text = ""
    for part in loc:
        text += f"[{part}]" if isinstance(part, int) else (f".{part}" if text else str(part))
    return text


def _relative_to(value: str | None, base: Path) -> str | None:
    if value is None or Path(value).is_absolute():
        return value
    return str(base / value)


def parse_scenes(data: Any, label: str) -> list[UserScene]:
    """Lista scen użytkownika (FR-26). Zbiera błędy wszystkich scen, z numerem sceny."""
    if not isinstance(data, list):
        raise BookInputError([f"{label}: oczekiwano listy scen z polami title i scene"])
    if not data:
        raise BookInputError([f"{label}: lista scen jest pusta"])
    scenes: list[UserScene] = []
    errors: list[str] = []
    for number, item in enumerate(data, start=1):
        if not isinstance(item, dict):
            errors.append(f"{label}: scena {number}: oczekiwano pól title i scene")
            continue
        try:
            scenes.append(UserScene.model_validate(item))
        except ValidationError as e:
            prefix = f"{label}: scena {number}"
            errors += [f"{prefix}: {_loc(err['loc'])}: {_message(err)}" for err in e.errors()]
    if errors:
        raise BookInputError(errors)
    return scenes


def load_scenes(path: Path, source: str = "--scenes") -> list[UserScene]:
    """Plik scen: lista YAML (albo JSON) w UTF-8 (FR-26). `source` to flaga albo klucz pliku
    parametrów, z którego pochodzi ścieżka."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise BookInputError([f"{source}: nie można odczytać {path}: {e.strerror}"]) from e
    return read_scenes(raw, path.name)


def read_scenes(raw: bytes, name: str) -> list[UserScene]:
    """Treść pliku scen o nazwie `name` (jak `load_scenes()`), np. wgranego w UI."""
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise BookInputError([f"{name}: to nie jest poprawny YAML w UTF-8 ({e})"]) from e
    return parse_scenes(data, name)


_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*#*\s*$")


def _character(data: Any, label: str) -> Character:
    if not isinstance(data, dict):
        raise BookInputError([f"{label}: oczekiwano pól look, name i personality"])
    try:
        return Character.model_validate(data)
    except ValidationError as e:
        raise BookInputError(
            [f"{label}: {_loc(err['loc'])}: {_message(err)}" for err in e.errors()]
        ) from e


def _character_sections(text: str, label: str) -> dict[str, str]:
    """Nagłówki `# Look`, `# Name` i `# Personality` z tekstem pod każdym."""
    sections: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if heading := _HEADING.match(line):
            key = heading.group(1).casefold()
            if key in sections:
                raise BookInputError([f"{label}: powtórzony nagłówek {heading.group(1)}"])
            current = sections[key] = []
        elif current is not None:
            current.append(line)
        elif line.strip():
            # Tekst bez nagłówka mógłby zanieść imię do promptów obrazu, więc to błąd.
            raise BookInputError(
                [f"{label}: tekst bez nagłówka; użyj nagłówków # Look, # Name i # Personality"]
            )
    return {key: "\n".join(lines) for key, lines in sections.items()}


def load_character(path: Path, source: str = "--character") -> Character:
    """Plik bohatera w UTF-8 (FR-27): YAML albo JSON z polami look, name i personality,
    a każdy inny plik (np. `.md`) z takimi nagłówkami."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        raise BookInputError([f"{source}: nie można odczytać {path}: {e.strerror}"]) from e
    return parse_character(raw, path.name)


def parse_character(raw: bytes, name: str) -> Character:
    """Treść pliku bohatera o nazwie `name` (jak `load_character()`), np. wgranego w UI;
    rozszerzenie nazwy mówi, czy to YAML, czy tekst z nagłówkami."""
    try:
        text = raw.decode("utf-8")
        if Path(name).suffix.lower() not in CHARACTER_YAML:
            return _character(_character_sections(text, name), name)
        data = yaml.safe_load(text)
    except UnicodeDecodeError as e:
        raise BookInputError([f"{name}: to nie jest plik w UTF-8 ({e})"]) from e
    except yaml.YAMLError as e:
        raise BookInputError([f"{name}: to nie jest poprawny YAML ({e})"]) from e
    return _character(data, name)


def character_text(character: Character) -> str:
    """Plik bohatera z nagłówkami `# Look`, `# Name` i `# Personality`, który
    `load_character()` wczyta z powrotem (biblioteka bohaterów do serii, UI-10)."""
    parts = [("Look", character.look), ("Name", character.name)]
    parts.append(("Personality", character.personality))
    return "\n".join(f"# {heading}\n{text}\n" for heading, text in parts if text)


def parse_characters(data: Any, label: str, base: Path) -> list[Character]:
    """Lista `characters` z pliku parametrów (FR-27). Element `file: ścieżka` wczytuje plik
    bohatera, liczony od `base`. Zbiera błędy wszystkich bohaterów."""
    if not isinstance(data, list):
        raise BookInputError([f"{label}: oczekiwano listy bohaterów z polem look albo file"])
    characters: list[Character] = []
    errors: list[str] = []
    for number, item in enumerate(data, start=1):
        who = f"{label}: bohater {number}"
        try:
            if not isinstance(item, dict) or "file" not in item:
                characters.append(_character(item, who))
            elif len(item) > 1 or not isinstance(item["file"], str):
                errors.append(f"{who}: file to ścieżka i nie łączy się z innymi polami")
            else:
                characters.append(load_character(base / item["file"], who))
        except BookInputError as e:
            errors += e.errors
    if errors:
        raise BookInputError(errors)
    return characters


def parse_character_flags(values: Sequence[str]) -> list[Character]:
    """Wartości `--character` (FR-27): opis wyglądu albo `@plik`, liczony od katalogu
    roboczego. Imię i charakter da się podać tylko w pliku."""
    characters: list[Character] = []
    errors: list[str] = []
    for number, value in enumerate(values, start=1):
        try:
            if value.startswith("@"):
                characters.append(load_character(Path(value[1:])))
            else:
                characters.append(_character({"look": value}, f"--character: bohater {number}"))
        except BookInputError as e:
            errors += e.errors
    if errors:
        raise BookInputError(errors)
    return characters


def load_book_file(path: Path) -> LoadedFile:
    """Plik YAML (albo JSON) parametrów książki. Plik z sekcją `input` (jak `manifest.json`)
    daje tylko ją. Ścieżki względne liczą się od katalogu pliku. Błędy mają ścieżkę klucza."""
    import hashlib

    label = path.name
    try:
        raw = path.read_bytes()
        data = yaml.safe_load(raw.decode("utf-8"))
    except OSError as e:
        raise BookInputError([f"--config-file: nie można odczytać {path}: {e.strerror}"]) from e
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise BookInputError([f"{label}: to nie jest poprawny YAML w UTF-8 ({e})"]) from e
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise BookInputError([f"{label}: plik musi być słownikiem kluczy, a jest {type(data)}"])
    if isinstance(data.get("input"), dict):
        data = {k: v for k, v in data["input"].items() if k not in MANIFEST_ONLY_KEYS}
    base = path.resolve().parent
    errors: list[str] = []
    scenes: list[UserScene] | None = None
    raw_scenes = data.get("scenes")
    if raw_scenes is not None:  # osobno, bo błędy podają numer sceny, a nie indeks
        data = {k: v for k, v in data.items() if k != "scenes"}
        source = f"{label}: scenes"
        try:
            if isinstance(raw_scenes, str):
                scenes = load_scenes(base / raw_scenes, source)
            else:
                scenes = parse_scenes(raw_scenes, source)
        except BookInputError as e:
            errors += e.errors
    characters: list[Character] | None = None
    raw_characters = data.get("characters")
    if raw_characters is not None:  # osobno, bo element może być ścieżką do pliku
        data = {k: v for k, v in data.items() if k != "characters"}
        try:
            # Pusta lista to książka bez bohaterów, jak brak klucza.
            characters = parse_characters(raw_characters, f"{label}: characters", base) or None
        except BookInputError as e:
            errors += e.errors
    try:
        book = BookInput.model_validate(data)
    except ValidationError as e:
        errors = [f"{label}: {_loc(err['loc'])}: {_message(err)}" for err in e.errors()] + errors
        raise BookInputError(errors) from e
    if errors:
        raise BookInputError(errors)
    update: dict[str, Any] = {
        "output_dir": _relative_to(book.output_dir, base),
        "scenes": scenes,
        "characters": characters,
    }
    if book.cover is not None:
        template = _relative_to(book.cover.template, base)
        update["cover"] = book.cover.model_copy(update={"template": template})
    if book.aplus is not None and book.aplus.comparison is not None:
        books = [
            b.model_copy(update={"book": _relative_to(b.book, base)}) for b in book.aplus.comparison
        ]
        update["aplus"] = book.aplus.model_copy(update={"comparison": books})
    return LoadedFile(
        path=path, sha256=hashlib.sha256(raw).hexdigest(), input=book.model_copy(update=update)
    )


def settings_defaults(config: AppConfig) -> BookInput:
    """Wartości z `settings.yaml` i domyślne z kodu: najniższe źródło przy scalaniu. Sekcje
    nie mają `max_cost`: bez jawnego limitu krok idzie za limitem książki (FR-10, #128)."""
    s = config.settings
    front = s.front_matter
    cover = s.cover
    return BookInput(
        format=DEFAULT_FORMAT,
        pages=DEFAULT_PAGES,
        market=s.default_market,
        strict=False,
        output_dir=DEFAULT_OUTPUT_DIR,
        single_sided=s.interior.single_sided,
        review_ideas=s.review_ideas,
        qa=s.qa,
        image_provider=s.providers.image,
        image_quality=s.image_quality,
        concurrency=s.concurrency,
        max_cost=s.max_cost_usd,
        log_level=s.log_level,
        first_page=front.first_page,
        instructions=front.instructions,
        copyright=front.copyright,
        copyright_owner=s.publisher.copyright_owner,
        front_matter=SectionInput(
            enabled=front.in_generate,
            qa=s.qa,
            image_quality=s.image_quality,
        ),
        belongs_to=SectionInput(qa=s.qa, image_quality=s.image_quality),
        cover=CoverInput(
            enabled=cover.in_generate,
            color=cover.colorize,
            select_pages=cover.select_pages,
            back_text=cover.back_text,
            spine_band=cover.spine_band.enabled,
            qa=cover.qa,
            image_quality=s.image_quality,
        ),
        aplus=AplusBookInput(
            layout=s.aplus.layout,
            color_page=s.aplus.color_page,
            feature_images=s.aplus.features.source == "generated",
            qa=s.aplus.features.qa,
            image_quality=s.image_quality,
            comparison=list(s.aplus.comparison.books),
        ),
    )


SETTINGS_SOURCE = "settings.yaml"


@dataclass
class Resolved:
    """Skuteczne parametry i źródło każdej podanej wartości (klucz z kropką → źródło)."""

    input: BookInput
    sources: dict[str, str] = field(default_factory=dict)
    file: LoadedFile | None = None

    def source(self, key: str) -> str:
        return self.sources.get(key, SETTINGS_SOURCE)

    def given(self, key: str) -> bool:
        """Wartość podana flagą albo w pliku, a nie wzięta z `settings.yaml`."""
        return key in self.sources

    @property
    def overrides(self) -> list[str]:
        """Klucze nadpisane flagami, gdy był plik parametrów."""
        if self.file is None:
            return []
        return sorted(k for k, v in self.sources.items() if v.startswith("--"))


def _flag(key: str) -> str:
    return FLAG_NAMES.get(key) or "--" + key.rsplit(".", 1)[-1].replace("_", "-")


def _items(model: BaseModel | None, prefix: str = "") -> Iterator[tuple[str, Any]]:
    if model is None:
        return
    for name in type(model).model_fields:
        value = getattr(model, name)
        key = f"{prefix}{name}"
        if isinstance(value, BaseModel):
            yield from _items(value, f"{key}.")
        elif value is not None:
            yield key, value


def _set(data: dict[str, Any], key: str, value: Any) -> None:
    *parents, last = key.split(".")
    for part in parents:
        data = data.setdefault(part, {})
    data[last] = value


def resolve_input(
    cli: BookInput,
    file: LoadedFile | None,
    config: AppConfig,
    cli_names: dict[str, str] | None = None,
) -> Resolved:
    """Scala flagi, plik i `settings.yaml` (FR-20). `cli_names` podaje nazwę flagi dla
    klucza, gdy różni się od nazwy klucza (np. `belongs_to.enabled` → `--belongs-to-page`)."""
    names = cli_names or {}
    merged: dict[str, Any] = {}
    sources: dict[str, str] = {}
    layers: list[tuple[BookInput | None, str | None]] = [
        (settings_defaults(config), None),
        (None if file is None else file.input, None if file is None else file.label),
        (cli, ""),
    ]
    for layer, label in layers:
        for key, value in _items(layer):
            _set(merged, key, value)
            if label is None:
                sources.pop(key, None)
            elif label:
                sources[key] = label
            else:
                sources[key] = names.get(key, _flag(key))
    return Resolved(_construct(merged), sources, file)


def _construct(data: dict[str, Any]) -> BookInput:
    """BookInput bez walidacji: plik jest już sprawdzony przy wczytaniu, a wartości flag
    sprawdzają polecenia (`_quality`, `_workers`, `validate_book_spec`) z własnymi
    komunikatami."""
    sections: dict[str, Any] = {}
    for name, model in (
        ("front_matter", SectionInput),
        ("belongs_to", SectionInput),
        ("cover", CoverInput),
        ("aplus", AplusBookInput),
    ):
        if name in data:
            sections[name] = model.model_construct(**data[name])
    return BookInput.model_construct(**{**data, **sections})


def source_errors(errors: list[str], resolved: Resolved) -> list[str]:
    """Komunikaty walidacji `--pages: …` z wartością z pliku: `kotki.yaml: pages: …`."""
    if resolved.file is None:
        return errors
    out = []
    for error in errors:
        for key in BOOK_KEYS:
            prefix = f"{_flag(key)}:"
            if error.startswith(prefix) and resolved.source(key) == resolved.file.label:
                error = f"{resolved.file.label}: {key}:{error[len(prefix) :]}"
                break
        out.append(error)
    return out


def _scenes_diff(scenes: list[UserScene], saved: list[UserScene]) -> str:
    if len(scenes) != len(saved):
        return f"liczba scen w pliku to {len(scenes)}, a w książce {len(saved)}"
    changed = [str(i) for i, (a, b) in enumerate(zip(scenes, saved, strict=True), 1) if a != b]
    return f"inne niż w książce są sceny {', '.join(changed)}"


def _grown(key: str, value: object, saved: object, before: object) -> bool:
    """Plik sprzed dodania stron (FR-32): mniej grafik albo początek scen książki, ale nie
    mniej niż przed pierwszym dodaniem (`before`). Książka, która nie rosła, nie ma `before`,
    więc mniejsza liczba w pliku jest jak dotąd błędem."""
    if not isinstance(before, int):
        return False
    if key == "pages":
        return isinstance(value, int) and isinstance(saved, int) and before <= value < saved
    if key == "scenes":
        return (
            isinstance(value, list)
            and isinstance(saved, list)
            and before <= len(value) < len(saved)
            and saved[: len(value)] == value
        )
    return False


def grown_book_notes(file: LoadedFile, manifest_input: BaseModel) -> list[str]:
    """Ostrzeżenia o pliku parametrów sprzed dodania stron (FR-32): wygrywa manifest."""
    notes = []
    for key in ("pages", "scenes"):
        value, saved = getattr(file.input, key), getattr(manifest_input, key, None)
        if _grown(key, value, saved, getattr(manifest_input, "pages_before_added", None)):
            count = len(saved) if isinstance(saved, list) else saved
            have = len(value) if isinstance(value, list) else value
            notes.append(
                f"{file.label}: {key}: plik ma {have}, a książka po dodaniu stron {count}; "
                "liczy się książka (manifest.json)"
            )
    return notes


def book_mismatch(file: LoadedFile, manifest_input: BaseModel) -> list[str]:
    """Klucze opisujące książkę, które w pliku różnią się od `input` w manifeście. Plik sprzed
    dodania stron (FR-32) nie jest błędem: `grown_book_notes()`."""
    problems = []
    for key in BOOK_KEYS:
        value = getattr(file.input, key)
        saved = getattr(manifest_input, key, None)
        if _grown(key, value, saved, getattr(manifest_input, "pages_before_added", None)):
            continue
        if key == "scenes" and value is not None and value != saved:
            problems.append(
                f"{file.label}: scenes: {_scenes_diff(value, saved or [])}; "
                f"poprawkę sceny gotowej książki wpisz w ideas.json"
            )
        elif key == "characters" and value is not None and value != saved:
            problems.append(f"{file.label}: characters: inni bohaterowie niż w książce")
        elif value is not None and value != saved:
            problems.append(f"{file.label}: {key}: {value!r}, a książka ma {saved!r}")
    if problems:
        problems.append(
            "plik opisuje inną książkę: zmiana tych wartości wymaga nowej książki "
            "albo kdp-studio ideas --redo"
        )
    return problems
