"""Nowa książka bez terminala (FR-25, UI-6): formularz → plik parametrów FR-20 → krok pomysłów.

Kontrole i plan woła strona w swoim procesie (`check_new_book()`, `new_book_plan()`), bez
wywołań API i bez zapisu, a błędy FR-02 (`--pages: …`) pokazuje pod polami, których dotyczą.
Dopiero „Potwierdź” zapisuje plik parametrów (zasada 2 z docs/ui.md) i uruchamia krok
pomysłów w osobnym procesie. Po nim strona książki prowadzi dalej (kreator, `wizard.py`).
Bohaterowie (FR-27) i własne sceny (FR-26) to osobne sekcje formularza (`story_form.py`, UI-10).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import streamlit as st

from kdp_studio.book_input import BookInput, CoverInput, SectionInput, settings_defaults
from kdp_studio.config import AppConfig
from kdp_studio.models import PAGES_MAX, PAGES_MIN
from kdp_studio.pipeline.cost import format_usd
from kdp_studio.pipeline.plan import StepPlan
from kdp_studio.services.common import read_config
from kdp_studio.services.errors import AppError
from kdp_studio.services.new_book import (
    NewBookRequest,
    NewBookResult,
    new_book_plan,
    write_book_file,
)
from kdp_studio.ui.book_page import BOOK_PARAM
from kdp_studio.ui.labels import plain, printing
from kdp_studio.ui.launch import UiArgs
from kdp_studio.ui.redo import NoteProgress, RedoKind, show_plan
from kdp_studio.ui.step_panel import step_panel, step_runner
from kdp_studio.ui.story_form import (
    Story,
    character_files,
    character_rows,
    characters_section,
    scene_count,
    scenes_on,
    scenes_section,
    story,
)

BOOK_FILES_DIR = "ksiazki"  # obok katalogu książek, jak w przykładach FR-20

# Stałe klucze widżetów (NFR-14).
FIELDS = {
    "theme": "new_theme",
    "age": "new_age",
    "style": "new_style",
    "format": "new_format",
    "pages": "new_pages",
    "market": "new_market",
    "single_sided": "new_sided",
    "front_matter": "new_front_matter",
    "copyright_owner": "new_owner",
    "cover": "new_cover",
    "max_cost": "new_max_cost",
}
CHECK_KEY = "new_check"
NEW = RedoKind(
    "new_book",
    "new-book",
    "new_book",
    ("książkę", "książki", "książek"),
    "Nowa książka",
    "z ponowieniami i weryfikacją pomysłów",
)
CONFIRM_KEY = NEW.key("confirm")
FORM_KEY = "new_form"
_ASKED = NEW.key("asked")  # wartości formularza, dla których pokazano plan
_TARGET = "new_book_target"  # katalog książki, której krok pomysłów uruchomiła ta sesja
# Flaga w komunikacie usługi → pole formularza; komunikaty FR-02 zaczynają się od flagi.
FLAGS = {
    "theme": "--theme",
    "age": "--age",
    "style": "--style",
    "format": "--format",
    "pages": "--pages",
    "market": "--market",
    "copyright_owner": "--copyright-owner",
    "max_cost": "--max-cost",
    "characters": "--character",  # UI-10: sekcja „Bohaterowie”
    "scenes": "--scenes",  # UI-10: tabela scen; numer sceny to numer wiersza
}


@dataclass
class Checked:
    """Wynik kontroli formularza: błędy przy polach, pozostałe błędy, ostrzeżenia i plan."""

    fields: dict[str, list[str]] = field(default_factory=dict)
    general: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    plan: StepPlan | None = None
    target: Path | None = None


def new_book_page(args: UiArgs, book: st.Page, books: st.Page) -> None:
    """Formularz nowej książki; `book` to strona książki, na którą przechodzi po pomysłach."""
    st.page_link(books, label="Wszystkie książki", icon=":material/arrow_back:")
    st.title("Nowa książka")
    target: str | None = st.session_state.get(_TARGET)
    run = None if target is None else step_runner().run_of(Path(target))
    if run is not None:
        if run.running:
            st.caption(plain(f"Katalog książki: {target}"))
            step_panel(run, True)
            return
        if isinstance(run.outcome, NewBookResult) and target is not None:
            # Wynik zostaje w przebiegu: strona książki pokaże go z przyciskami kreatora.
            del st.session_state[_TARGET]
            st.switch_page(book, query_params={BOOK_PARAM: Path(target).name})
        step_panel(run, False)  # błąd kroku; formularz niżej pozwala go poprawić
    try:
        config = read_config()
    except AppError as e:
        for line in e.errors:
            st.error(plain(line))
        return
    st.markdown(
        "Parametry trafią do pliku książki (FR-20) w katalogu "
        f"`{str(_files_dir(args)).replace('`', '')}`, a pierwszy krok wymyśli sceny stron, tytuł, "
        "słowa kluczowe i opis. Po nim przejrzysz pomysły, zanim zapłacisz za grafiki."
    )
    _defaults(config)
    values, extras = _values(args)
    asked = st.session_state.get(_ASKED) == _fingerprint(values, extras)
    checked = _check(config, values, extras) if asked else Checked()
    _form(config, checked, args)
    for line in checked.general:
        st.error(plain(line))
    if not asked:
        st.button(
            "Sprawdź i pokaż plan",
            key=CHECK_KEY,
            icon=":material/request_quote:",
            type="primary",
            on_click=_ask,
            args=(args,),
        )
        return
    if checked.plan is None or checked.target is None:
        return
    for note in checked.notes:
        st.caption(plain(note))
    show_plan(NEW, checked.plan)
    plan = checked.plan
    blocked = plan.limit_reached or not plan.api_calls
    st.button(
        f"Potwierdź: zapisz parametry i wymyśl pomysły za {format_usd(plan.cost_usd)}",
        key=CONFIRM_KEY,
        type="primary",
        icon=":material/check:",
        on_click=_start,
        args=(args, checked.target),
        disabled=blocked,
    )


def _files_dir(args: UiArgs) -> Path:
    return args.output_dir.parent / BOOK_FILES_DIR


def _defaults(config: AppConfig) -> None:
    """Wartości startowe pól z settings.yaml; wiek i styl nie mają domyślnych. Liczba stron
    zostaje w sesji także wtedy, gdy przy własnych scenach pola nie widać."""
    pages = FIELDS["pages"]
    if pages in st.session_state:
        st.session_state[pages] = st.session_state[pages]
    d = settings_defaults(config)
    starting = {
        "theme": "",
        "format": d.format,
        "pages": d.pages,
        "market": d.market,
        "single_sided": d.single_sided,
        "front_matter": bool(d.front_matter and d.front_matter.enabled),
        "copyright_owner": d.copyright_owner or "",
        "cover": bool(d.cover and d.cover.enabled),
        "max_cost": d.max_cost,
    }
    for name, value in starting.items():
        if value is not None:  # wiek i styl zaczynają od `index=None` w polu wyboru
            st.session_state.setdefault(FIELDS[name], value)


def _get(name: str) -> object:
    return st.session_state.get(FIELDS[name])


def _values(args: UiArgs) -> tuple[BookInput, Story]:
    """Wartości formularza jako częściowe wejście (FR-20); puste pole to „nie podano”.
    Przy własnych scenach liczbę stron wyznaczają sceny (FR-26). Drugi element to bohaterowie
    i sceny z ich błędami: z błędem nie trafiają do wejścia."""
    theme = str(_get("theme") or "").strip()
    owner = str(_get("copyright_owner") or "").strip()
    limit = _get("max_cost")
    extras = story()
    values = BookInput.model_validate(
        {
            "theme": theme or None,
            "age": _get("age"),
            "style": _get("style"),
            "format": _get("format"),
            "pages": None if scenes_on() else _get("pages"),
            "market": _get("market"),
            "single_sided": _get("single_sided"),
            "copyright_owner": owner or None,
            # Limit całej książki: sekcje bez własnego limitu idą za nim (FR-10, #128).
            "max_cost": limit,
            "front_matter": SectionInput(enabled=bool(_get("front_matter"))),
            "cover": CoverInput(enabled=bool(_get("cover"))),
            "characters": extras.characters,
            "scenes": extras.scenes,
            "output_dir": str(args.output_dir),
        }
    )
    return values, extras


def _fingerprint(values: BookInput, extras: Story) -> str:
    """Odcisk wszystkich pól, także bohaterów i scen z błędem, których nie ma w `values`."""
    return json.dumps([values.model_dump(mode="json"), extras.raw], sort_keys=True)


def _ask(args: UiArgs) -> None:
    """Wartości z chwili kliknięcia: pole zatwierdzone tuż przed nim już je zmieniło."""
    st.session_state[_ASKED] = _fingerprint(*_values(args))


def _check(config: AppConfig, values: BookInput, extras: Story) -> Checked:
    """Kontrole kroku 1 i plan, bez wywołań API i bez zapisu; błędy przypisane do pól.
    Błąd bohaterów albo scen (`parse_characters()`, `parse_scenes()`) nie daje planu, ale
    usługa i tak sprawdza resztę formularza, żeby wszystkie błędy były widać naraz."""
    progress = NoteProgress()
    request = NewBookRequest(values=values)
    checked = Checked()
    for section, lines in extras.errors.items():
        checked.fields.setdefault(section, []).extend(lines)
    plan: StepPlan | None
    try:
        plan = new_book_plan(config, request, progress)
    except AppError as e:
        for line in e.errors:
            name = _field_of(line)
            if name is None:
                checked.general.append(line)
            else:
                checked.fields.setdefault(name, []).append(line)
        plan = None
    checked.notes = progress.lines
    if plan is not None and not extras.errors:
        checked.plan = plan
        checked.target = Path(plan.book)
    return checked


def _field_of(error: str) -> str | None:
    for name, flag in FLAGS.items():
        if error.startswith(f"{flag}:") or f"{flag} " in error:
            return name
    return None


def _errors(checked: Checked, name: str) -> None:
    for line in checked.fields.get(name, []):
        st.error(plain(line), icon=":material/error:")


def _form(config: AppConfig, checked: Checked, args: UiArgs) -> None:
    """Pola formularza; opisy profili pod wyborem, błędy pod polem, którego dotyczą."""
    with st.container(border=True, key=FORM_KEY):
        st.text_input(
            "Temat",
            key=FIELDS["theme"],
            placeholder="np. Dinozaury na wakacjach",
            help="Po polsku albo po angielsku; z tematu model wymyśli sceny wszystkich stron.",
        )
        _errors(checked, "theme")
        characters_section(args.output_dir, checked.fields.get("characters", []))
        left, right = st.columns(2)
        with left:
            _profile("Wiek", "age", {k: (p.name, p.description) for k, p in config.ages.items()})
            _errors(checked, "age")
            _profile(
                "Styl", "style", {k: (p.name, p.description) for k, p in config.styles.items()}
            )
            _errors(checked, "style")
            _profile(
                "Format",
                "format",
                {k: (p.name, p.description) for k, p in config.formats.items()},
            )
            _errors(checked, "format")
        with right:
            if scenes_on():  # FR-26: tyle stron, ile scen
                st.number_input(
                    "Liczba stron z grafikami",
                    value=scene_count(),
                    disabled=True,
                    help="Przy własnych scenach liczba stron to liczba scen.",
                )
            else:
                st.number_input(
                    "Liczba stron z grafikami",
                    min_value=PAGES_MIN,
                    max_value=PAGES_MAX,
                    step=1,
                    key=FIELDS["pages"],
                )
            _errors(checked, "pages")
            markets = config.markets.markets
            st.selectbox(
                "Rynek Amazon",
                list(markets),
                key=FIELDS["market"],
                format_func=lambda k: f"{k} ({markets[k].domain})",
                help="Język i pisownia metadanych, słowa kluczowe i ceny (FR-19).",
            )
            _errors(checked, "market")
            st.radio(
                "Druk",
                [True, False],
                format_func=printing,
                key=FIELDS["single_sided"],
                horizontal=True,
                help="Jednostronny: każda grafika z pustym tyłem (D8).",
            )
            st.number_input(
                "Limit kosztu książki (USD)",
                min_value=0.01,
                step=0.5,
                format="%.2f",
                key=FIELDS["max_cost"],
                help="Wszystkie kroki tej książki razem (FR-10).",
            )
            _errors(checked, "max_cost")
        cast = [row["name"] or f"character {n}" for n, row in enumerate(character_rows(), 1)]
        scenes_section(cast, checked.fields.get("scenes", []))
        st.toggle(
            "Strony wstępne z grafiką (strona 1 i instrukcja)",
            key=FIELDS["front_matter"],
            help="Bez nich składanie zrobi stronę 1 z samym tekstem i stronę praw autorskich.",
        )
        st.text_input(
            "Właściciel praw autorskich",
            key=FIELDS["copyright_owner"],
            help="Na stronie praw autorskich (FR-23): pseudonim, imię i nazwisko albo firma.",
        )
        _errors(checked, "copyright_owner")
        st.toggle(
            "Okładka jako ostatni krok",
            key=FIELDS["cover"],
            help="Przód z pokolorowanej strony, tył i grzbiet od modelu, cover.pdf (FR-15).",
        )


def _profile(label: str, name: str, options: dict[str, tuple[str, str]]) -> None:
    """Wybór profilu: nazwa z YAML i klucz jak w CLI; pod nim opis profilu (FR-12)."""
    st.selectbox(
        label,
        list(options),
        index=None,
        key=FIELDS[name],
        placeholder="Wybierz",
        format_func=lambda key: f"{options[key][0]} · {key}",
    )
    chosen = _get(name)
    if isinstance(chosen, str) and chosen in options:
        st.caption(plain(options[chosen][1]))


def _start(args: UiArgs, target: Path) -> None:
    """Zapis pliku parametrów i krok pomysłów. Katalog książek idzie też w `values`, bo
    ścieżka z pliku wskazywałaby ten sam katalog inną drogą (`ksiazki/../output`), a pod
    nią UI szuka przebiegu kroku. Pole zmienione tuż przed kliknięciem chowa plan i nic
    nie startuje: płatny krok tylko dla wartości z pokazanego planu."""
    values, extras = _values(args)
    if st.session_state.get(_ASKED) != _fingerprint(values, extras) or extras.errors:
        return
    path = write_book_file(_files_dir(args) / f"{target.name}.yaml", values, character_files())
    request = NewBookRequest(values=BookInput(output_dir=values.output_dir), config_file=path)
    step_runner().start(target, "new-book", request)
    st.session_state[_TARGET] = str(target)
    st.session_state.pop(_ASKED, None)
