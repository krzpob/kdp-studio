"""FR-03a: weryfikacja pomysłów przed generowaniem grafik.

Osobne wywołanie LLM z listą kontrolną ocenia każdy pomysł: `ok`, `revise` (drobna
poprawka, np. dodanie elementu tematu, zamiast zużywania zapasu) albo `reject`.
Odrzucone zastępuje zapas; gdy zapasu brakuje, generator dogenerowuje nowe pomysły,
które też przechodzą weryfikację. Tańsze niż wyrzucenie gotowej grafiki (FR-07).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field

from kdp_studio.characters import scene_cast
from kdp_studio.config import AppConfig
from kdp_studio.models import (
    BookIdeas,
    BookSpec,
    Character,
    FlaggedIdea,
    IdeaReview,
    PageIdea,
    RejectedIdea,
    RevisedIdea,
)
from kdp_studio.pipeline.diversity import (
    DiversityLimits,
    Issue,
    diversity_report,
    measure,
    redo_hints,
    swap_with_reserve,
    total_excess,
)
from kdp_studio.pipeline.ideas import (
    ACTION_HELP,
    CAST_HELP,
    CHARACTERS_HELP,
    SETTING_HELP,
    SUBJECT_HELP,
    THEME_RULE,
    IdeaGenerator,
    page_id,
    profile_prompt,
    reserve_count,
    tag,
)
from kdp_studio.pipeline.protected import BookNames, book_names
from kdp_studio.providers.base import ProviderError, TextProvider, Usage

DEFAULT_MAX_TOPUPS = 2


class _Verdict(BaseModel):
    id: str = Field(description="Idea id exactly as given, e.g. idea_07.")
    verdict: Literal["ok", "revise", "reject"]
    reason: str = Field(description="Short reason in Polish; empty when the verdict is ok.")
    revised_title: str = Field(description="Only for revise; otherwise empty.")
    revised_scene: str = Field(description="Only for revise: the full corrected scene, English.")
    revised_elements: list[str] = Field(description="Only for revise; otherwise empty.")
    revised_subject: str = Field(description="Only for revise; otherwise empty. " + SUBJECT_HELP)
    revised_characters: int = Field(description="Only for revise; otherwise 0. " + CHARACTERS_HELP)
    revised_action: str = Field(description="Only for revise; otherwise empty. " + ACTION_HELP)
    revised_setting: str = Field(description="Only for revise; otherwise empty. " + SETTING_HELP)
    revised_cast: list[str] = Field(
        default_factory=list, description="Only for revise; otherwise empty. " + CAST_HELP
    )


class _Review(BaseModel):
    verdicts: list[_Verdict]


# FR-03b: poprawki dla różnorodności całej książki.
class _BalancedIdea(BaseModel):
    id: str = Field(description="Id of the changed idea exactly as given, e.g. idea_07.")
    title: str
    scene: str = Field(description="The full new scene in English, only what is visible.")
    elements: list[str] = Field(description="Main objects visible in the scene.")
    subject: str = Field(description=SUBJECT_HELP)
    characters: int = Field(description=CHARACTERS_HELP)
    action: str = Field(description=ACTION_HELP)
    setting: str = Field(description=SETTING_HELP)
    cast: list[str] = Field(default_factory=list, description=CAST_HELP)
    reason: str = Field(description="Short reason in Polish.")


class _Balance(BaseModel):
    ideas: list[_BalancedIdea]


REVIEW_SYSTEM = """\
You review page ideas for a coloring book before any picture is drawn. Pictures are \
expensive, so catch ideas that do not fit now. Judge every idea against this checklist:

1. Theme. {theme_rule}
2. Distinct: not a near-duplicate of another idea in the list or of an already accepted idea. \
For near-duplicates, keep the first one and reject the later one.
3. Audience: the number of subjects and the complexity fit the target audience.
4. Format: the composition fits the page format.
5. Drawable: one single scene that works as black-and-white line art, with no text, letters, \
numbers, signs or speech bubbles in the picture.
6. Legal: no copyrighted or trademarked characters, franchises, brands or logos.

Verdicts:
- ok: the idea passes every point.
- revise: the idea is good but needs a small change to pass, most often adding a concrete \
theme element (e.g. a kitten baker becomes a kitten baking gingerbread cookies). Return the \
full corrected title, scene (English, only what is visible) and elements.
- reject: the idea fails at its core (off-theme subject, duplicate, needs text, protected \
character, wrong audience) and a small change would not fix it.

Return exactly one verdict for every idea id under "Ideas to review". Write `reason` in Polish.

Calibration:
- Most ideas in a decent list are ok. Do not polish ideas that already pass: return ok \
without changes.
- Revise or reject only ideas that clearly fail a point, above all scenes that would look the \
same on any other day or belong to a different occasion.
- When you revise several ideas, vary the added theme elements instead of adding the same \
object (for example a decorated tree) to all of them; variety across pages matters.
"""

# FR-26: dopisek do REVIEW_SYSTEM, gdy na liście są sceny użytkownika.
AUTHOR_SCENES_RULE = """
Ideas whose line ends with "{mark}" were written by the book's author and are never changed or \
replaced. Judge them by the same checklist, but use only ok or reject: reject means "warn the \
author", with the problem in `reason`. Leave all revised fields empty for them. When a reserve \
idea repeats an author's scene, reject the reserve idea.
"""
AUTHOR_MARK = "(author's scene)"

# FR-27: dopisek do REVIEW_SYSTEM, gdy książka ma bohaterów.
CHARACTERS_REVIEW_RULE = """
7. Recurring characters: the idea follows the rules for them given below. Its scene agrees with \
their `look`, `scene` and `elements` use the `reference` and never a name, and `cast` lists \
exactly the recurring characters that the scene shows. Fix a small mistake with revise. An idea \
without any of them is fine: never reject or revise it for that, because a program counts these \
pages. When you revise an idea, keep its recurring characters and return all of them in \
`revised_cast`.
"""

REVIEW_USER = """\
{profile}
Already accepted ideas (do not judge; use only to spot duplicates):
{accepted}

Ideas to review:
{pending}
"""


BALANCE_SYSTEM = """\
You improve the variety of a coloring book. Its page ideas are good one by one, but the book \
as a whole repeats itself. A program counted the problems below; trust its numbers.

Rules:
- Change at most {budget} ideas, and only ideas listed as candidates of a problem.
- A changed idea must still pass every check: {theme_rule} It fits the audience and the page \
format, is one single scene for black-and-white line art with no text, letters or numbers, \
has no copyrighted characters or brands, and differs from every other idea in the book.
- Fix a problem without creating another: do not replace a repeated action, place or object \
with one that is already common in the book.
- Keep the spirit of the idea where you can, e.g. the same activity with a second character, \
or the same character in a new place.
- Return each changed idea in full, with its tags. Write `reason` in Polish.
"""

# FR-27: dopisek do BALANCE_SYSTEM, gdy książka ma bohaterów.
CHARACTERS_BALANCE_RULE = """\
- Follow the rules for the recurring characters. Keep those that an idea already shows.
"""

BALANCE_USER = """\
{profile}
Problems:
{problems}

Book pages (reserve ideas are not shown):
{pages}
"""


def _listing(ideas: Sequence[PageIdea], *, tags: bool = False) -> str:
    lines = []
    for idea in ideas:
        line = f"{idea.id} | {idea.title} | {idea.scene} | elements: {', '.join(idea.elements)}"
        if tags:
            line += (
                f" | subject: {idea.subject}, characters: {idea.characters}, "
                f"action: {idea.action}, setting: {idea.setting}"
            )
        if idea.cast is not None:
            line += f" | cast: {', '.join(idea.cast) or 'none'}"
        if idea.source == "user":
            line += f" {AUTHOR_MARK}"
        lines.append(line)
    return "\n".join(lines) or "(none)"


def build_balance_prompts(
    spec: BookSpec,
    config: AppConfig,
    pages: Sequence[PageIdea],
    issues: Sequence[Issue],
    budget: int,
) -> tuple[str, str]:
    system = BALANCE_SYSTEM.format(budget=budget, theme_rule=THEME_RULE)
    if spec.characters:
        system += CHARACTERS_BALANCE_RULE
    problems = "\n".join(
        f"- {issue.instruction()} Candidates: {', '.join(issue.ids)}." for issue in issues
    )
    user = BALANCE_USER.format(
        profile=profile_prompt(spec, config), problems=problems, pages=_listing(pages, tags=True)
    )
    return system, user


def build_review_prompts(
    spec: BookSpec, config: AppConfig, pending: Sequence[PageIdea], accepted: Sequence[PageIdea]
) -> tuple[str, str]:
    system = REVIEW_SYSTEM.format(theme_rule=THEME_RULE)
    if spec.characters:
        system += CHARACTERS_REVIEW_RULE
    if any(idea.source == "user" for idea in pending):
        system += AUTHOR_SCENES_RULE.format(mark=AUTHOR_MARK)
    user = REVIEW_USER.format(
        profile=profile_prompt(spec, config),
        accepted=_listing(accepted),
        pending=_listing(pending),
    )
    return system, user


def _flagged(scenes: Sequence[PageIdea], verdicts: dict[str, _Verdict]) -> list[FlaggedIdea]:
    """Uwagi do scen użytkownika (FR-26): każdy werdykt inny niż `ok` to tylko ostrzeżenie."""
    return [
        FlaggedIdea(id=scene.id, reason=verdict.reason.strip() or "bez podanego powodu")
        for scene in scenes
        if (verdict := verdicts.get(scene.id)) is not None and verdict.verdict != "ok"
    ]


def _key(text: str) -> str:
    return re.sub(r"[\W_]+", " ", text.casefold()).strip()


@dataclass(frozen=True)
class ReviewResult:
    ideas: BookIdeas  # z ostateczną numeracją i śladem w `review`
    usage: Usage
    warnings: list[str] = field(default_factory=list)


@dataclass
class IdeaReviewer:
    provider: TextProvider
    config: AppConfig
    max_topups: int = DEFAULT_MAX_TOPUPS

    def _judge(
        self, spec: BookSpec, pending: Sequence[PageIdea], accepted: Sequence[PageIdea]
    ) -> tuple[dict[str, _Verdict], Usage]:
        system, user = build_review_prompts(spec, self.config, pending, accepted)
        review, usage = self.provider.complete_json(system, user, _Review)
        return {v.id.strip(): v for v in review.verdicts}, usage

    @staticmethod
    def _apply(
        pending: Sequence[PageIdea],
        verdicts: dict[str, _Verdict],
        accepted: list[PageIdea],
        rejected: list[RejectedIdea],
        revised: list[tuple[PageIdea, RevisedIdea]],
        seen: set[str],
        characters: Sequence[Character],
        names: BookNames | None = None,
    ) -> None:
        """Werdykty jednej rundy: przyjęte i poprawione do `accepted`, reszta do `rejected`.

        Pomysł (także po poprawce) z chronioną nazwą odrzuca kod, bez względu na werdykt
        modelu (FR-21)."""
        for idea in pending:
            verdict = verdicts.get(idea.id)  # brak werdyktu: pomysł zostaje
            final = idea
            if verdict is not None and verdict.verdict == "reject":
                rejected.append(
                    RejectedIdea(title=idea.title, scene=idea.scene, reason=verdict.reason)
                )
                continue
            if verdict is not None and verdict.verdict == "revise":
                if not verdict.revised_scene.strip():
                    rejected.append(
                        RejectedIdea(title=idea.title, scene=idea.scene, reason=verdict.reason)
                    )
                    continue
                final = PageIdea(
                    id=idea.id,
                    title=verdict.revised_title.strip() or idea.title,
                    scene=verdict.revised_scene,
                    elements=[e.strip() for e in verdict.revised_elements if e.strip()]
                    or list(idea.elements),
                    subject=tag(verdict.revised_subject) or idea.subject,
                    characters=verdict.revised_characters or idea.characters,
                    action=tag(verdict.revised_action) or idea.action,
                    setting=tag(verdict.revised_setting) or idea.setting,
                    cast=scene_cast(characters, verdict.revised_cast),
                )
            hits = [] if names is None else names.idea_problems(final)
            if hits:
                found = ", ".join(dict.fromkeys(h.split(": ", 1)[1] for h in hits))
                rejected.append(
                    RejectedIdea(
                        title=idea.title, scene=idea.scene, reason=f"chroniona nazwa: {found}"
                    )
                )
                continue
            if _key(final.scene) in seen:
                rejected.append(RejectedIdea(title=idea.title, scene=idea.scene, reason="duplikat"))
                continue
            seen.add(_key(final.scene))
            accepted.append(final)
            if final is not idea:
                revised.append(
                    (
                        final,
                        RevisedIdea(
                            id=idea.id,
                            original_title=idea.title,
                            original_scene=idea.scene,
                            reason=verdict.reason if verdict else "",
                        ),
                    )
                )

    def _balance(
        self,
        spec: BookSpec,
        pages: list[PageIdea],
        limits: DiversityLimits,
        names: BookNames | None = None,
    ) -> tuple[list[PageIdea], list[tuple[PageIdea, RevisedIdea]], Usage]:
        """Jedno wywołanie LLM poprawiające pomysły, które psują rozkład (FR-03b).

        Poprawka przechodzi tylko wtedy, gdy zmniejsza problemy rozkładu, więc model nie
        może ich pogorszyć. Zwraca strony, ślad poprawek i zużycie.
        """
        issues = measure(pages, limits)
        if not issues:
            return pages, [], Usage()
        budget = total_excess(issues)
        candidates = {idea_id for issue in issues for idea_id in issue.ids}
        system, user = build_balance_prompts(spec, self.config, pages, issues, budget)
        response, usage = self.provider.complete_json(system, user, _Balance)

        pages = list(pages)
        index = {idea.id: i for i, idea in enumerate(pages)}
        changed: list[tuple[PageIdea, RevisedIdea]] = []
        current = budget
        for proposal in response.ideas:
            idea_id = proposal.id.strip()
            done = {note.id for _, note in changed}
            if len(changed) >= budget or idea_id not in candidates - done or idea_id not in index:
                continue
            i = index[idea_id]
            original = pages[i]
            if not proposal.scene.strip():
                continue
            scenes = {_key(p.scene) for j, p in enumerate(pages) if j != i}
            if _key(proposal.scene) in scenes:
                continue
            new = PageIdea(
                id=idea_id,
                title=proposal.title.strip() or original.title,
                scene=proposal.scene,
                elements=[e.strip() for e in proposal.elements if e.strip()],
                subject=tag(proposal.subject),
                characters=max(proposal.characters, 0),
                action=tag(proposal.action),
                setting=tag(proposal.setting),
                cast=scene_cast(spec.characters, proposal.cast),
            )
            if names is not None and names.idea_problems(new):  # FR-21
                continue
            trial = [*pages[:i], new, *pages[i + 1 :]]
            score = total_excess(measure(trial, limits))
            if score >= current:
                continue
            pages, current = trial, score
            changed.append(
                (
                    new,
                    RevisedIdea(
                        id=idea_id,
                        original_title=original.title,
                        original_scene=original.scene,
                        reason=f"różnorodność: {proposal.reason}".rstrip(": "),
                    ),
                )
            )
        return pages, changed, usage

    def review(self, spec: BookSpec, ideas: BookIdeas, generator: IdeaGenerator) -> ReviewResult:
        """Weryfikacja wszystkich pomysłów. Scen użytkownika (FR-26) nie zmienia, nie odrzuca
        ani nie przestawia: uwagi do nich to ostrzeżenia. Zapas ocenia jak zwykle."""
        expected = spec.pages + reserve_count(spec.pages, self.config.settings.reserve_ratio)
        own = [idea for idea in ideas.pages if idea.source == "user"]
        flagged: list[FlaggedIdea] = []
        accepted: list[PageIdea] = []
        rejected: list[RejectedIdea] = []
        revised: list[tuple[PageIdea, RevisedIdea]] = []  # (poprawiony pomysł, ślad)
        seen: set[str] = set()
        usage = Usage()
        pending = list(ideas.pages)
        next_number = len(pending) + 1
        added = rounds = 0
        names = book_names(self.config, spec, ideas.theme_check)

        while True:
            rounds += 1
            verdicts, call_usage = self._judge(spec, pending, accepted)
            usage += call_usage
            if rounds == 1 and own:
                flagged = _flagged(own, verdicts)
                accepted += own
                seen |= {_key(idea.scene) for idea in own}
                pending = [idea for idea in pending if idea.source != "user"]
            self._apply(
                pending, verdicts, accepted, rejected, revised, seen, spec.characters, names
            )

            missing = expected - len(accepted)
            if missing <= 0 or rounds > self.max_topups:
                break
            known = accepted + [
                PageIdea(id="idea_00", title=r.title, scene=r.scene, elements=[]) for r in rejected
            ]
            pending, call_usage = generator.generate_more(spec, missing, known, next_number)
            usage += call_usage
            next_number += len(pending)
            added += len(pending)
            if not pending:
                break

        if len(accepted) < spec.pages:
            raise ProviderError(
                f"po weryfikacji zostało {len(accepted)} dobrych pomysłów, a potrzeba "
                f"{spec.pages} (odrzucono {len(rejected)}, dogenerowano {added})"
            )
        # FR-03b: wyrównanie rozkładu na stronach książki, najpierw zamianą z zapasem (bez API),
        # potem jednym wywołaniem LLM dla tego, czego zapas nie naprawił. Strony ze scenami
        # użytkownika (FR-26) tylko mierzymy.
        limits = DiversityLimits.from_config(spec, self.config, ideas.theme_anchors)
        book, reserve = accepted[: spec.pages], accepted[spec.pages : expected]
        moved = 0
        balanced: list[tuple[PageIdea, RevisedIdea]] = []
        if not own:
            book, reserve, moved = swap_with_reserve(book, reserve, limits)
            book, balanced, call_usage = self._balance(spec, book, limits, names)
            usage += call_usage
            revised += balanced
        accepted = book + reserve
        diversity = diversity_report(book, limits, moved_from_reserve=moved, revised=len(balanced))

        titles = {idea.id: idea.title for idea in own}
        warnings = [f"Twoja scena {f.id} „{titles[f.id]}”: {f.reason}" for f in flagged]
        if len(accepted) < expected:
            warnings.append(
                f"po weryfikacji zapas na odrzucone strony to {len(accepted) - spec.pages} "
                f"zamiast {expected - spec.pages}"
            )
        warnings += [f"różnorodność: {issue}" for issue in diversity.issues]

        # Ostateczna numeracja idea_01… w kolejności przyjęcia.
        final_ids = {
            idea.id: f"idea_{i:02d}" for i, idea in enumerate(accepted[:expected], start=1)
        }
        pages = [idea.model_copy(update={"id": final_ids[idea.id]}) for idea in accepted[:expected]]
        trail = [
            note.model_copy(update={"id": final_ids[idea.id]})
            for idea, note in revised
            if idea.id in final_ids
        ]
        result = ideas.model_copy(
            update={
                "pages": pages,
                "review": IdeaReview(
                    rejected=rejected, revised=trail, flagged=flagged, added=added, rounds=rounds
                ),
                "diversity": diversity,
            }
        )
        return ReviewResult(ideas=result, usage=usage, warnings=warnings)

    def _fresh(
        self,
        spec: BookSpec,
        ideas: BookIdeas,
        count: int,
        others: Sequence[PageIdea],
        generator: IdeaGenerator,
        rejected: list[RejectedIdea],
        *,
        review: bool,
        hints: Sequence[str],
    ) -> _Fresh:
        """Do `count` nowych pomysłów różnych od całej książki, przejrzanych (gdy `review`)
        względem `others`, w najwyżej `1 + max_topups` rundach. Odrzucone dopisuje do
        `rejected`; id są tymczasowe, od największego numeru w książce."""
        fresh: list[PageIdea] = []
        revised: list[tuple[PageIdea, RevisedIdea]] = []
        seen = {_key(idea.scene) for idea in ideas.pages}
        usage = Usage()
        next_number = next_idea_number(ideas.pages)
        added = rounds = 0
        names = book_names(self.config, spec, ideas.theme_check)
        while len(fresh) < count and rounds <= self.max_topups:
            rounds += 1
            known = [
                *ideas.pages,
                *fresh,
                *(
                    PageIdea(id="idea_00", title=r.title, scene=r.scene, elements=[])
                    for r in rejected
                ),
            ]
            pending, call_usage = generator.generate_more(
                spec, count - len(fresh), known, next_number, hints
            )
            usage += call_usage
            next_number += len(pending)
            added += len(pending)
            if not pending:
                break
            verdicts: dict[str, _Verdict] = {}
            if review:
                verdicts, call_usage = self._judge(spec, pending, [*others, *fresh])
                usage += call_usage
            self._apply(pending, verdicts, fresh, rejected, revised, seen, spec.characters, names)
        return _Fresh(fresh[:count], revised, usage, added, rounds)

    def replace(
        self,
        spec: BookSpec,
        ideas: BookIdeas,
        ids: Sequence[str],
        generator: IdeaGenerator,
        *,
        review: bool = True,
    ) -> ReviewResult:
        """FR-17 `--redo`: nowe pomysły w miejsce `ids`, z tymi samymi id.

        Nowe pomysły różnią się od wszystkich w książce, także od zastępowanych, i przechodzą
        weryfikację (gdy `review`). Zastąpione trafiają do śladu `review.rejected`.
        """
        targets = list(dict.fromkeys(ids))
        by_id = {idea.id: idea for idea in ideas.pages}
        others = [idea for idea in ideas.pages if idea.id not in targets]
        rejected: list[RejectedIdea] = [
            RejectedIdea(title=by_id[i].title, scene=by_id[i].scene, reason="zastąpiony (--redo)")
            for i in targets
        ]
        # Nowe pomysły trafiają na miejsce zastępowanych, więc wskazówki liczą się z reszty
        # stron książki: czego jest już dość i czego brakuje (FR-03b).
        limits = DiversityLimits.from_config(spec, self.config, ideas.theme_anchors)
        book_rest = [i for i in ideas.pages[: spec.pages] if i.id not in targets]
        hints = redo_hints(book_rest, limits, spec.pages, spec.pages - len(book_rest))
        done = self._fresh(
            spec, ideas, len(targets), others, generator, rejected, review=review, hints=hints
        )
        fresh = done.ideas
        if len(fresh) < len(targets):
            raise ProviderError(
                f"udało się wymyślić {len(fresh)} z {len(targets)} nowych pomysłów "
                f"(odrzucono {len(rejected) - len(targets)})"
            )
        new_ids = {idea.id: target for idea, target in zip(fresh, targets, strict=False)}
        replacements = {
            new_ids[idea.id]: idea.model_copy(update={"id": new_ids[idea.id]}) for idea in fresh
        }
        pages = [replacements.get(idea.id, idea) for idea in ideas.pages]
        history = _history(ideas.review, rejected, done, new_ids)
        diversity = diversity_report(pages[: spec.pages], limits)
        result = ideas.model_copy(
            update={"pages": pages, "review": history, "diversity": diversity}
        )
        warnings = [f"różnorodność: {issue}" for issue in diversity.issues]
        return ReviewResult(ideas=result, usage=done.usage, warnings=warnings)

    def extend(
        self,
        spec: BookSpec,
        ideas: BookIdeas,
        needed: int,
        wanted: int,
        generator: IdeaGenerator,
        *,
        review: bool = True,
    ) -> ExtendResult:
        """FR-32: `wanted` nowych pomysłów dla książki `spec` (już z nową liczbą stron), z
        czego `needed` dostanie nowe strony, a reszta uzupełni zapas QA.

        `ideas` ma pomysły stron książki na początku (w kolejności stron), potem zapas.
        Nowe pomysły dostają kolejne id; za mało pomysłów na strony to ProviderError, za mało
        na zapas to ostrzeżenie. Pomysły na strony biorą pierwsze dobre, więc wskazówki
        różnorodności liczą się z obecnych stron książki.
        """
        limits = DiversityLimits.from_config(spec, self.config, ideas.theme_anchors)
        book = ideas.pages[: spec.pages - needed]
        hints = redo_hints(book, limits, spec.pages, needed)
        rejected: list[RejectedIdea] = []
        done = self._fresh(
            spec, ideas, wanted, ideas.pages, generator, rejected, review=review, hints=hints
        )
        if len(done.ideas) < needed:
            raise ProviderError(
                f"udało się wymyślić {len(done.ideas)} z {needed} pomysłów na nowe strony "
                f"(odrzucono {len(rejected)})"
            )
        first = next_idea_number(ideas.pages)
        new_ids = {idea.id: page_id(first + i) for i, idea in enumerate(done.ideas)}
        fresh = [idea.model_copy(update={"id": new_ids[idea.id]}) for idea in done.ideas]
        warnings = []
        if len(fresh) < wanted:
            warnings.append(
                f"zapas na odrzucone strony uzupełniony o {len(fresh) - needed} pomysłów "
                f"zamiast {wanted - needed}"
            )
        return ExtendResult(
            pages=fresh[:needed],
            reserve=fresh[needed:],
            review=_history(ideas.review, rejected, done, new_ids),
            usage=done.usage,
            warnings=warnings,
        )

    def review_new(
        self,
        spec: BookSpec,
        ideas: BookIdeas,
        pending: Sequence[PageIdea],
        others: Sequence[PageIdea],
    ) -> tuple[list[PageIdea], IdeaReview, Usage]:
        """Jedna runda weryfikacji nowych pomysłów `pending` względem `others`, bez
        dogenerowania (FR-32: zapas z wywołania tłumaczącego nowe sceny). Zwraca przyjęte,
        ślad przeglądu i zużycie."""
        names = book_names(self.config, spec, ideas.theme_check)
        verdicts, usage = self._judge(spec, pending, others)
        accepted: list[PageIdea] = []
        rejected: list[RejectedIdea] = []
        revised: list[tuple[PageIdea, RevisedIdea]] = []
        seen = {_key(idea.scene) for idea in ideas.pages}
        self._apply(pending, verdicts, accepted, rejected, revised, seen, spec.characters, names)
        done = _Fresh(accepted, revised, usage, 0, 1)
        return accepted, _history(ideas.review, rejected, done, {}), usage


@dataclass(frozen=True)
class _Fresh:
    ideas: list[PageIdea]
    revised: list[tuple[PageIdea, RevisedIdea]]
    usage: Usage
    added: int
    rounds: int


@dataclass(frozen=True)
class ExtendResult:
    pages: list[PageIdea]  # pomysły na nowe strony, z ostatecznymi id
    reserve: list[PageIdea]  # nowe pomysły zapasowe
    review: IdeaReview  # ślad przeglądu z poprzednimi rundami
    usage: Usage
    warnings: list[str] = field(default_factory=list)


def _history(
    old: IdeaReview | None,
    rejected: Sequence[RejectedIdea],
    done: _Fresh,
    new_ids: dict[str, str],
) -> IdeaReview:
    """Ślad przeglądu książki z dopisanymi odrzuceniami i poprawkami (`new_ids`: id tymczasowe
    → ostateczne; bez wpisu id zostaje)."""
    trail = [
        note.model_copy(update={"id": new_ids.get(idea.id, idea.id)})
        for idea, note in done.revised
        if not new_ids or idea.id in new_ids
    ]
    old = old or IdeaReview(rounds=0)
    return IdeaReview(
        rejected=[*old.rejected, *rejected],
        revised=[*old.revised, *trail],
        flagged=old.flagged,
        added=old.added + done.added,
        rounds=old.rounds + done.rounds,
    )


def next_idea_number(ideas: Sequence[PageIdea]) -> int:
    """Następny wolny numer `idea_NN` (id spoza wzorca się nie liczą)."""
    numbers = [int(m[1]) for i in ideas if (m := re.fullmatch(r"idea_(\d+)", i.id))]
    return max(numbers, default=0) + 1
