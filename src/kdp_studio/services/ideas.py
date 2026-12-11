"""Usługa pomysłów (FR-17, FR-03, FR-25 UI-5): poprawki `ideas.json` i nowe pomysły (`--redo`).

`save_ideas()` zapisuje `ideas.json` poprawiony w UI tak, jak po ręcznej edycji: tym samym
modelem Pydantic, atomowo, pod blokadą książki, po kontroli przypisania stron i chronionych
nazw (FR-21), więc błąd widać przy zapisie, a nie dopiero przy kroku grafik. Zmienione
metadane od razu składają nowy `description.html` (bez wywołań API).

`redo_ideas()` to `ideas <książka> --redo`: nowe pomysły od modelu tekstowego w miejsce
wskazanych, z tymi samymi id; `redo_ideas_plan()` mówi to samo bez wywołań API (`--plan`, #90),
a UI pokazuje z niego koszt przed potwierdzeniem.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from kdp_studio.book_input import Resolved
from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas, BookSpec
from kdp_studio.observability import StepTimer, log_event
from kdp_studio.pipeline.book import (
    BookError,
    assigned_manifest,
    check_assignment,
    parse_ideas,
    spec_from_manifest,
)
from kdp_studio.pipeline.cost import CostTracker, format_usd
from kdp_studio.pipeline.idea_review import DEFAULT_MAX_TOPUPS, IdeaReviewer
from kdp_studio.pipeline.ideas import (
    IdeaGenerator,
    edited_metadata,
    keyword_support,
    metadata_warnings,
)
from kdp_studio.pipeline.manifest import Manifest, sha256_bytes, sha256_text
from kdp_studio.pipeline.output import IDEAS_FILE, PROMPTS_FILE, write_json_atomic
from kdp_studio.pipeline.plan import Estimator, PlanItem, StepPlan
from kdp_studio.pipeline.prompts import PromptBuilder
from kdp_studio.pipeline.protected import book_names, ideas_problems
from kdp_studio.pipeline.published import metadata_errors, pages_reminder
from kdp_studio.providers.base import ProviderError, TextProvider
from kdp_studio.services.common import (
    Request,
    book_session,
    check_log_level,
    load_book_ideas,
    open_book,
)
from kdp_studio.services.description import write_description
from kdp_studio.services.errors import DataError, ProviderFailedError
from kdp_studio.services.progress import Progress, run_step, warn
from kdp_studio.services.providers import (
    REGISTRY,
    ProviderFactory,
    book_limit,
    cost_limit,
    cost_tracker,
    given_limit,
    save_limit,
    text_provider,
)
from kdp_studio.services.published import warn_published
from kdp_studio.validation import plural

_log = logging.getLogger(__name__)


# --- Kontrola pomysłów (wspólna z krokiem grafik) ----------------------------------------------


def assignment_errors(manifest: Manifest, ideas: BookIdeas) -> list[str]:
    """Błędy przypisania pomysłów do stron, tak jak zobaczy je krok grafik (FR-17)."""
    return check_assignment(assigned_manifest(manifest, ideas), ideas)


def protected_errors(config: AppConfig, manifest: Manifest, ideas: BookIdeas) -> list[str]:
    """Chronione nazwy (FR-21) w metadanych, w pomysłach na stronach i w ich promptach."""
    spec = spec_from_manifest(manifest)
    names = book_names(config, spec, ideas.theme_check)
    assigned = {page.idea_id for page in assigned_manifest(manifest, ideas).pages}
    problems = ideas_problems(names, ideas, assigned)
    builder = PromptBuilder(spec, config)
    problems += [
        f"{idea.id}: prompt obrazu: {problem.removeprefix('prompt: ')}"
        for idea in ideas.pages
        if idea.id in assigned
        for problem in names.names.problems([("prompt", builder.page_prompt(idea).prompt)])
    ]
    return [f"{IDEAS_FILE}: chroniona nazwa: {problem}" for problem in dict.fromkeys(problems)]


def warn_keyword_support(
    progress: Progress, ideas: BookIdeas, pages: int, target: Path, where: str | None = None
) -> None:
    """Słowa kluczowe tematu bez pokrycia w stronach (FR-03); metadane zostają bez zmian."""
    if issues := keyword_support(ideas, pages):
        warn(
            progress,
            [
                "słowa kluczowe obiecują motyw, którego strony nie pokazują: "
                + ", ".join(issues)
                + f"; popraw je w {where or target / IDEAS_FILE} albo w KDP"
            ],
        )


# --- Zapis poprawionego ideas.json ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class SaveIdeasRequest(Request):
    """Cała treść `ideas.json` po poprawce, jak przy ręcznej edycji pliku. Z `values` liczy
    się `log_level`. `expected_sha256`: suma pliku, który użytkownik poprawiał; gdy na dysku
    jest już inny (krok, edytor), zapis odmawia, żeby nie zgubić tamtych zmian."""

    book: Path
    ideas: dict[str, Any]
    expected_sha256: str | None = None


@dataclass(frozen=True)
class SaveIdeasResult:
    changed: list[str]  # id pomysłów ze zmianami
    metadata: bool  # zmienione metadane: nowy description.html
    regenerate: list[str]  # strony z grafiką i nową sceną: krok grafik narysuje je od nowa

    @property
    def complete(self) -> bool:
        return True


def save_ideas(config: AppConfig, request: SaveIdeasRequest, progress: Progress) -> SaveIdeasResult:
    """Zapisuje poprawiony `ideas.json` pod blokadą książki; zły plik to DataError i nic się
    nie zmienia. Bez wywołań API."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    target = request.book
    with book_session(target, level):
        writer = open_book(target)
        manifest = writer.manifest
        path = target / IDEAS_FILE
        try:
            current = path.read_bytes()
        except OSError as e:
            raise DataError([f"brak {path}: {e.strerror}"]) from e
        if request.expected_sha256 is not None and sha256_bytes(current) != request.expected_sha256:
            raise DataError(
                [
                    f"{IDEAS_FILE} zmienił się od otwarcia strony (krok albo edycja w innym "
                    "programie). Odśwież stronę i popraw pomysły jeszcze raz."
                ]
            )
        try:
            old: BookIdeas | None = parse_ideas(current, path.name)
        except BookError:
            old = None  # zapis może naprawić plik zepsuty ręczną edycją
        ideas = _validated(request.ideas)
        metadata = old is None or ideas.book != old.book
        published = manifest.published
        if published is not None:  # FR-28: tytuł i podtytuł zablokowane w KDP
            before = (
                (published.title, published.subtitle)
                if old is None
                else (old.book.title, old.book.subtitle)
            )
            locked = metadata_errors(manifest, before, (ideas.book.title, ideas.book.subtitle))
            if locked:
                raise DataError([f"metadane: {line}" for line in locked])
        if metadata:
            book, problems = edited_metadata(ideas.book)
            if problems:
                raise DataError([f"metadane: {problem}" for problem in problems])
            ideas = ideas.model_copy(update={"book": book})
        errors = assignment_errors(manifest, ideas) or protected_errors(config, manifest, ideas)
        if errors:
            raise DataError(errors)

        old_by_id = {} if old is None else {idea.id: idea for idea in old.pages}
        changed = [idea.id for idea in ideas.pages if old_by_id.get(idea.id) != idea]
        write_json_atomic(path, ideas)
        log_event(_log, logging.INFO, "ideas_edited", ideas=changed, metadata=metadata)
        progress.info(
            f"Zapisano: {path} (zmienione pomysły: {', '.join(changed) or 'brak'}"
            + (", metadane" if metadata else "")
            + ")"
        )
        spec = spec_from_manifest(manifest)
        regenerate = _new_scenes(config, spec, manifest, ideas)
        if regenerate:
            progress.info(
                f"Strony z nową sceną ({', '.join(regenerate)}) dostaną nowe grafiki przy "
                f"kroku grafik (kdp-studio images {target}), płatnie."
            )
        if metadata:
            warn(progress, metadata_warnings(ideas.book, spec, config))
            write_description(config, writer, target, ideas.book, progress)
        warn_keyword_support(progress, ideas, spec.pages, target)
    return SaveIdeasResult(changed=changed, metadata=metadata, regenerate=regenerate)


def _validated(data: dict[str, Any]) -> BookIdeas:
    """Model `ideas.json` z danych od adaptera; błędy z id pomysłu zamiast numeru wiersza."""
    try:
        return BookIdeas.model_validate(data)
    except ValidationError as e:
        pages = data.get("pages")
        problems = []
        for err in e.errors():
            loc = list(err["loc"])
            where = "ideas.json"
            if len(loc) >= 2 and loc[0] == "pages" and isinstance(loc[1], int):
                row = pages[loc[1]] if isinstance(pages, list) and loc[1] < len(pages) else None
                idea_id = row.get("id") if isinstance(row, dict) else None
                where, loc = (str(idea_id) if idea_id else f"pomysł {loc[1] + 1}"), loc[2:]
            elif loc and loc[0] == "book":
                where, loc = "metadane", loc[1:]
            field_name = ".".join(str(x) for x in loc)
            problems.append(f"{where}: {field_name}: {err['msg']}" if field_name else where)
        raise DataError(problems) from e


def _new_scenes(
    config: AppConfig, spec: BookSpec, manifest: Manifest, ideas: BookIdeas
) -> list[str]:
    """Strony z grafiką, których prompt zmienił się po zapisie (`plan_images()` je odnowi)."""
    builder = PromptBuilder(spec, config)
    by_id = {idea.id: idea for idea in ideas.pages}
    return [
        page.name
        for page in assigned_manifest(manifest, ideas).pages
        if page.raw_sha256 is not None
        and page.idea_id in by_id
        and page.prompt_sha256 != sha256_text(builder.page_prompt(by_id[page.idea_id]).prompt)
    ]


# --- Nowe pomysły w miejsce wskazanych (--redo) --------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class RedoIdeasRequest(Request):
    """Z `values` liczą się `review_ideas` (domyślnie jak przy kroku 1, z manifestu),
    `max_cost` i `log_level`. `ids`: pomysły do zastąpienia, np. `idea_07`."""

    book: Path
    ids: list[str]


@dataclass(frozen=True)
class NewIdea:
    id: str
    title: str
    scene: str
    page: str | None  # strona z tym pomysłem; None: zapas QA


@dataclass(frozen=True)
class RedoIdeasResult:
    ideas: list[NewIdea]
    redone: list[str]  # strony z grafiką: krok grafik narysuje je od nowa
    fresh: list[str]  # strony bez grafiki, które dostaną nowy pomysł
    cost_usd: float  # koszt tego uruchomienia

    @property
    def complete(self) -> bool:
        return True


@dataclass(frozen=True)
class _RedoSetup:
    ideas: BookIdeas
    ids: list[str]
    review: bool


def _redo_setup(request: RedoIdeasRequest, review: bool | None, manifest: Manifest) -> _RedoSetup:
    """Kontrole bez wywołań API, wspólne dla kroku i planu."""
    target = request.book
    ideas = load_book_ideas(target)
    ids = list(dict.fromkeys(i.strip() for i in request.ids if i.strip()))
    if not ids:
        raise DataError(["--redo: podaj id pomysłów, np. idea_07,idea_19"])
    known = {idea.id for idea in ideas.pages}
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise DataError([f"--redo: nie ma pomysłów {', '.join(unknown)} w {IDEAS_FILE}"])
    own = [idea.id for idea in ideas.pages if idea.id in ids and idea.source == "user"]
    if own:
        raise DataError(
            [
                f"--redo: {', '.join(own)} to Twoje sceny (--scenes), model ich nie wymyśla. "
                f"Popraw je po angielsku w {target / IDEAS_FILE}"
            ]
        )
    return _RedoSetup(ideas, ids, manifest.input.review_ideas if review is None else review)


def _review_flag(resolved: Resolved) -> bool | None:
    """Weryfikacja podana flagą albo w formularzu; None: jak przy kroku 1 (manifest)."""
    return resolved.input.review_ideas if resolved.given("review_ideas") else None


def redo_ideas(
    config: AppConfig,
    request: RedoIdeasRequest,
    progress: Progress,
    factory: ProviderFactory = REGISTRY,
) -> RedoIdeasResult:
    """Nowe pomysły w miejsce wskazanych, pod blokadą książki (FR-17 `ideas --redo`)."""
    resolved = request.resolve(config)
    level = check_log_level(config, resolved.input.log_level)
    review = _review_flag(resolved)
    manifest = open_book(request.book).manifest
    _redo_setup(request, review, manifest)  # błędy danych przed utworzeniem dostawcy
    provider = text_provider(config, factory)
    given = given_limit(resolved)
    limit = book_limit(config, manifest, given)
    costs = cost_tracker(config, limit, [provider.model], manifest.cost_usd)
    with book_session(request.book, level):
        save_limit(config, open_book(request.book), given, progress)
        with run_step(progress, StepTimer(), "redo", costs):
            return _redo_step(config, request, review, provider, costs, progress)


def _redo_step(
    config: AppConfig,
    request: RedoIdeasRequest,
    review: bool | None,
    provider: TextProvider,
    costs: CostTracker,
    progress: Progress,
) -> RedoIdeasResult:
    target = request.book
    writer = open_book(target)  # pod blokadą: stan sprzed chwili mógł się zmienić
    spec = spec_from_manifest(writer.manifest)
    setup = _redo_setup(request, review, writer.manifest)
    warn_published(progress, writer.manifest, setup.ideas.book)
    reminder = pages_reminder(writer.manifest)
    if reminder is not None:
        warn(progress, [reminder])
    ids = setup.ids
    progress.info(
        f"Wymyślam {plural(len(ids), 'nowy pomysł', 'nowe pomysły', 'nowych pomysłów')} "
        f"w miejsce {', '.join(ids)} ({provider.name}, {provider.model})…"
    )
    generator = IdeaGenerator(provider, config)
    try:
        result = IdeaReviewer(provider, config).replace(
            spec, setup.ideas, ids, generator, review=setup.review
        )
    except ProviderError as e:
        raise ProviderFailedError([str(e)]) from e
    warn(progress, result.warnings)
    ideas = result.ideas
    by_id = {idea.id: idea for idea in ideas.pages}
    for idea_id in ids:
        progress.info(f"  {idea_id}: {by_id[idea_id].title}: {by_id[idea_id].scene}")
    warn_keyword_support(progress, ideas, spec.pages, target)
    write_json_atomic(target / IDEAS_FILE, ideas)
    prompts = PromptBuilder(spec, config).build(ideas)
    write_json_atomic(target / PROMPTS_FILE, prompts)
    cost = costs.add("ideas", provider.model, result.usage)
    writer.add_ideas_cost(result.usage, cost)
    log_event(
        _log,
        logging.INFO,
        "ideas_redone",
        ids=ids,
        input_tokens=result.usage.input_tokens,
        output_tokens=result.usage.output_tokens,
        cost_usd=cost,
    )
    usage = result.usage
    progress.info(
        f"Zapisano: {target / IDEAS_FILE}, tokeny: {usage.input_tokens} wejście / "
        f"{usage.output_tokens} wyjście, koszt {format_usd(cost)}."
    )
    pages = [p for p in assigned_manifest(writer.manifest, ideas).pages if p.idea_id in ids]
    redone = [p.name for p in pages if p.raw_sha256 is not None or p.attempts > 0]
    fresh = [p.name for p in pages if p.name not in redone]
    if redone:
        progress.info(
            f"Strony z nowymi pomysłami ({', '.join(redone)}) zostaną wygenerowane ponownie "
            f"przy `kdp-studio images {target}`."
        )
    if fresh:
        progress.info(
            f"Nowe pomysły trafią na strony {', '.join(fresh)} przy `kdp-studio images {target}`."
        )
    page_of = {p.idea_id: p.name for p in pages}
    return RedoIdeasResult(
        ideas=[NewIdea(i, by_id[i].title, by_id[i].scene, page_of.get(i)) for i in ids],
        redone=redone,
        fresh=fresh,
        cost_usd=cost,
    )


def redo_ideas_plan(config: AppConfig, request: RedoIdeasRequest) -> StepPlan:
    """Plan `ideas --redo` z szacowanym kosztem (#90): te same kontrole co krok, bez wywołań
    API, bez blokady i bez zmian w plikach.

    Jedno wywołanie modelu tekstowego wymyśla wszystkie nowe pomysły, drugie (z weryfikacją,
    FR-03a) je ocenia. Pomysły odrzucone przez weryfikację model dopisuje w kolejnych
    rundach, najwyżej `DEFAULT_MAX_TOPUPS` razy: to górna granica.
    """
    resolved = request.resolve(config)
    check_log_level(config, resolved.input.log_level)
    review = _review_flag(resolved)
    manifest = open_book(request.book).manifest
    setup = _redo_setup(request, review, manifest)
    settings = config.settings
    model = settings.models.text
    limit = cost_limit(config, book_limit(config, manifest, given_limit(resolved)), [model])
    estimator = Estimator(settings.api_pricing, settings.cost_estimate)
    per_round = 2 if setup.review else 1
    reason = "nowe pomysły w miejsce wskazanych, te same id" + (
        ", z weryfikacją" if setup.review else ", bez weryfikacji"
    )
    item = PlanItem(
        name=", ".join(setup.ids),
        reason=reason,
        calls=[estimator.call("text", model, per_round, per_round * (1 + DEFAULT_MAX_TOPUPS))],
    )
    return StepPlan(
        step="ideas",
        book=str(request.book),
        items=[item],
        notes=_redo_notes(manifest, setup.ideas, setup.ids),
        book_cost_usd=manifest.cost_usd,
        limit_usd=limit,
    )


def _redo_notes(manifest: Manifest, ideas: BookIdeas, ids: Sequence[str]) -> list[str]:
    pages = {p.idea_id: p for p in assigned_manifest(manifest, ideas).pages}
    notes = []
    for idea_id in ids:
        page = pages.get(idea_id)
        if page is None:
            notes.append(f"{idea_id}: zapasowy pomysł dla QA, bez strony.")
        elif page.raw_sha256 is not None or page.attempts > 0:
            notes.append(
                f"{idea_id} ({page.name}): stara grafika zostaje do kroku grafik, który narysuje "
                "nową (osobny koszt)."
            )
        else:
            notes.append(f"{idea_id} ({page.name}): strona bez grafiki dostanie nowy pomysł.")
    return notes
