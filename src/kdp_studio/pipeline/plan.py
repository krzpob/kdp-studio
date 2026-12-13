"""Plan kroku z szacowanym kosztem, bez wywołań API i bez zmian w plikach (#90, FR-10, FR-17).

`--plan` w `images`, `belongs-to`, `front-matter`, `cover` i `aplus` mówi, co krok zrobi (strony
do wygenerowania, strony wstępne, części okładki, kolumny A+) i ile to może kosztować, zanim
cokolwiek zostanie wydane; `--json` daje ten sam plan do odczytu przez UI (FR-25, UI-4).

Koszt to szacunek: tokeny jednego wywołania z `settings.cost_estimate`, ceny z `api_pricing`.
Każde wywołanie ma dwie liczby: bez ponowień (`count`, każda grafika i każda ocena udaje się za
pierwszym razem) i górną granicę z ponowieniami QA (`max_count`). Plan nie liczy ponowień po
błędach przejściowych dostawcy, bo nieudane wywołanie nie kosztuje.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, computed_field

from kdp_studio.config import ApiPricing, CostEstimate
from kdp_studio.models import BookIdeas, BookPrompts
from kdp_studio.pipeline.aplus import FeatureWork
from kdp_studio.pipeline.aplus_backdrop import BackdropWork
from kdp_studio.pipeline.book import ImagesPlan, never_generated, plan_images, sync_order
from kdp_studio.pipeline.cost import COST_DIGITS, usage_cost
from kdp_studio.pipeline.manifest import Manifest
from kdp_studio.providers.base import Usage

CallKind = Literal["image", "image_reference", "vision", "text"]

# Nazwy wywołań w wyjściu tekstowym.
CALL_LABELS: dict[CallKind, str] = {
    "image": "grafiki",
    "image_reference": "grafiki z referencją",
    "vision": "oceny modelem z wizją",
    "text": "wywołania modelu tekstowego",
}


def _usd(amount: float) -> float:
    return round(amount, COST_DIGITS)


class PlannedCall(BaseModel):
    """Wywołania jednego rodzaju dla jednej pozycji planu."""

    model_config = ConfigDict(extra="forbid")

    kind: CallKind
    model: str
    quality: str | None = None  # jakość grafiki; None dla modeli tekstu i wizji
    count: int  # bez ponowień
    max_count: int  # górna granica z ponowieniami QA
    unit_cost_usd: float  # szacowany koszt jednego wywołania

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cost_usd(self) -> float:
        return _usd(self.count * self.unit_cost_usd)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_cost_usd(self) -> float:
        return _usd(self.max_count * self.unit_cost_usd)


class PlanItem(BaseModel):
    """Jedna rzecz do zrobienia: strona, strona wstępna, część okładki, kolumna A+."""

    model_config = ConfigDict(extra="forbid")

    name: str
    reason: str  # po polsku: dlaczego krok to robi
    calls: list[PlannedCall] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cost_usd(self) -> float:
        return _usd(sum(c.cost_usd for c in self.calls))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_cost_usd(self) -> float:
        return _usd(sum(c.max_cost_usd for c in self.calls))


class StepPlan(BaseModel):
    """Plan kroku: pozycje, uwagi i koszt względem limitu książki (FR-10)."""

    model_config = ConfigDict(extra="forbid")

    step: str  # nazwa polecenia: images, belongs-to, front-matter, cover, aplus
    book: str  # katalog książki
    items: list[PlanItem] = []
    notes: list[str] = []  # co krok zrobi bez wywołań API albo czego nie zrobi
    book_cost_usd: float  # koszt książki z manifestu przed krokiem
    limit_usd: float  # limit kosztu książki (--max-cost albo max_cost_usd)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def cost_usd(self) -> float:
        """Szacowany koszt kroku bez ponowień."""
        return _usd(sum(i.cost_usd for i in self.items))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_cost_usd(self) -> float:
        """Górna granica kosztu kroku z ponowieniami QA."""
        return _usd(sum(i.max_cost_usd for i in self.items))

    @computed_field  # type: ignore[prop-decorator]
    @property
    def api_calls(self) -> bool:
        """Czy krok wywoła API (płatny krok)."""
        return any(c.count or c.max_count for i in self.items for c in i.calls)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def limit_reached(self) -> bool:
        """Książka wydała już limit: krok z wywołaniami API nie wystartuje (kod 3)."""
        return self.book_cost_usd >= self.limit_usd

    @computed_field  # type: ignore[prop-decorator]
    @property
    def within_limit(self) -> bool:
        """Koszt bez ponowień mieści się w limicie książki."""
        return self.book_cost_usd + self.cost_usd < self.limit_usd

    @computed_field  # type: ignore[prop-decorator]
    @property
    def max_within_limit(self) -> bool:
        """Górna granica mieści się w limicie; inaczej krok może stanąć na limicie (kod 3)."""
        return self.book_cost_usd + self.max_cost_usd < self.limit_usd


@dataclass(frozen=True)
class Estimator:
    """Szacowany koszt wywołań z tokenów `cost_estimate` i cen `api_pricing`.

    Model bez ceny to `KeyError`: CLI sprawdza cennik (`missing_prices`) przed planem.
    """

    pricing: ApiPricing
    tokens: CostEstimate

    def unit_cost(self, kind: CallKind, model: str, quality: str | None = None) -> float:
        tokens = self.tokens
        if kind == "vision":
            usage = Usage(
                input_tokens=tokens.vision.input_tokens,
                output_tokens=tokens.vision.output_tokens,
            )
        elif kind == "text":
            usage = Usage(
                input_tokens=tokens.text.input_tokens, output_tokens=tokens.text.output_tokens
            )
        else:
            image = tokens.image
            reference = kind == "image_reference"
            prompt = image.reference_input_tokens if reference else image.input_tokens
            usage = Usage(input_tokens=prompt, output_tokens=image.output_for(quality or "medium"))
        return usage_cost(self.pricing.models[model], usage)

    def call(
        self,
        kind: CallKind,
        model: str,
        count: int,
        max_count: int | None = None,
        quality: str | None = None,
    ) -> PlannedCall:
        return PlannedCall(
            kind=kind,
            model=model,
            quality=quality if kind in ("image", "image_reference") else None,
            count=count,
            max_count=count if max_count is None else max(count, max_count),
            unit_cost_usd=self.unit_cost(kind, model, quality),
        )


@dataclass(frozen=True)
class ImageCalls:
    """Model obrazu i opcjonalnie model z wizją (QA) jednego kroku."""

    estimator: Estimator
    model: str
    quality: str
    vision: str | None = None  # model QA; None: bez kontroli jakości

    def attempts(
        self, name: str, reason: str, tries: int, kind: CallKind = "image", qa: bool = True
    ) -> PlanItem:
        """Pozycja z jedną grafiką (i oceną, gdy `qa`) bez ponowień i `tries` z ponowieniami."""
        calls = [self.estimator.call(kind, self.model, 1, tries, self.quality)]
        if qa and self.vision is not None:
            calls.append(self.estimator.call("vision", self.vision, 1, tries))
        return PlanItem(name=name, reason=reason, calls=calls)


def page_items(
    plan: ImagesPlan, calls: ImageCalls, qa_max_retries: int, qa_max_ideas: int
) -> list[PlanItem]:
    """Strony kroku 2 (FR-17). Z QA strona ma najwyżej `qa_max_ideas × (1 + qa_max_retries)`
    grafik, ale zapasowe pomysły są wspólne dla książki (`plan.reserve`), więc górna granica
    przydziela je kolejnym stronom, aż się skończą. Bez QA każda strona to jedna grafika."""
    per_idea = 1 + qa_max_retries if calls.vision is not None else 1
    reserve = len(plan.reserve) if calls.vision is not None else 0
    items = []
    for job in plan.jobs:
        extra = min(qa_max_ideas - 1, reserve)
        reserve -= extra
        items.append(calls.attempts(job.name, plan.reasons[job.name], per_idea * (1 + extra)))
    return items


def images_plan(
    book_dir: Path,
    manifest: Manifest,
    ideas: BookIdeas,
    prompts: BookPrompts,
    redo: Sequence[int],
    calls: ImageCalls,
    qa_max_retries: int,
    qa_max_ideas: int,
) -> tuple[list[PlanItem], list[str]]:
    """Pozycje i uwagi kroku 2 z `plan_images()`, na kopii manifestu: strony z `--redo`
    dostają `action: regenerate` tylko w planie, a manifest i pliki zostają bez zmian."""
    manifest = manifest.model_copy(deep=True)
    if never_generated(manifest):
        sync_order(manifest, ideas)
    for page in manifest.pages:
        if page.page in redo:
            page.action = "regenerate"
    plan = plan_images(book_dir, manifest, ideas, prompts)
    names = {page.page: page.name for page in manifest.pages}
    notes = [f"{names[n]}: własna wersja surowej grafiki, zostaje" for n, _ in plan.edited]
    if calls.vision is not None and plan.jobs:
        notes.append(f"Zapasowe pomysły dla QA: {len(plan.reserve)}.")
    return page_items(plan, calls, qa_max_retries, qa_max_ideas), notes


def front_item(calls: ImageCalls, name: str, reason: str, max_retries: int) -> PlanItem:
    """Strona wstępna z modelu (FR-14, FR-23): grafika ponawiana po pełnym polu napisu albo
    odrzuceniu przez QA, najwyżej `max_retries` razy, potem układ zapasowy bez modelu."""
    return calls.attempts(name, reason, 1 + max_retries)


def cover_items(
    estimator: Estimator,
    *,
    image: str | None,
    vision: str | None,
    quality: str,
    select: bool,
    qa: bool,
    outpaint: bool,
    max_retries: int,
) -> list[PlanItem]:
    """Wywołania okładki (FR-15). `image` None: bez koloru (szkic, bez modelu obrazu)."""
    items = []
    if select and vision is not None:
        items.append(
            PlanItem(
                name="wybór stron",
                reason="model z wizją proponuje przód i miniatury z arkusza stron",
                calls=[estimator.call("vision", vision, 1)],
            )
        )
    if image is not None:
        tries = 1 + max_retries
        items.append(
            PlanItem(
                name="przód",
                reason="kolorowanie wybranej strony (ponowienie po napisie w pasie tytułu)",
                calls=[estimator.call("image_reference", image, 1, tries, quality)],
            )
        )
        back = [estimator.call("image_reference", image, 1, tries, quality)]
        if vision is not None:  # ocena przodu, gdy tył nie powstaje jako dorysowanie
            back.append(estimator.call("vision", vision, 0 if outpaint else 1, 1))
        items.append(
            PlanItem(
                name="tył i grzbiet",
                reason="tło tyłu z grzbietem (ponowienie po widocznym styku z przodem)",
                calls=back,
            )
        )
    if qa and vision is not None:
        items.append(
            PlanItem(
                name="QA okładki",
                reason="model z wizją sprawdza gotową okładkę",
                calls=[estimator.call("vision", vision, 1)],
            )
        )
    return items


FEATURE_REASONS = {
    "new": "brak aktualnej grafiki z modelu",
    "redo": "--redo-feature",
    "check": "zapisana grafika bez kontroli",
}


BACKDROP_REASONS: dict[BackdropWork, str] = {
    "new": "jedno tło z modelu na książkę, dla trzech banerów",
    "check": "zapisane tło bez kontroli (odrzucone powstanie ponownie)",
}


def aplus_items(
    estimator: Estimator,
    *,
    text: str | None,
    image: str | None,
    vision: str | None,
    quality: str,
    color_page: str | None,
    features: Sequence[FeatureWork],
    feature_tries: int,
    backdrop: BackdropWork | None = None,
    in_banners: bool = False,
) -> list[PlanItem]:
    """Wywołania A+ (FR-24). `text`: model tekstów, gdy trzeba je napisać (jedna próba
    i najwyżej jedna poprawka po zakazanych sformułowaniach). `vision`: kontrola grafik kolumn
    i tła banerów (`backdrop`, układ `banners`), z tą samą liczbą prób `feature_tries`."""
    items = []
    if text is not None:
        items.append(
            PlanItem(
                name="teksty A+",
                reason="nowe albo zmienione dane książki (poprawka po zakazanych sformułowaniach)",
                calls=[estimator.call("text", text, 1, 2)],
            )
        )
    if image is not None and color_page is not None:
        items.append(
            PlanItem(
                name=f"pokolorowana strona {color_page}",
                reason="baner „przed i po” bez aktualnej pokolorowanej strony"
                if in_banners
                else "--color-page bez aktualnej pokolorowanej strony",
                calls=[estimator.call("image_reference", image, 1, 1, quality)],
            )
        )
    if image is not None and backdrop is not None:
        first = 0 if backdrop == "check" else 1  # zapisane tło najpierw dostaje tylko kontrolę
        calls = [estimator.call("image", image, first, feature_tries, quality)]
        if vision is not None:
            checks = feature_tries + (1 if backdrop == "check" else 0)
            calls.append(estimator.call("vision", vision, 1, checks))
        items.append(PlanItem(name="tło banerów", reason=BACKDROP_REASONS[backdrop], calls=calls))
    for work in features:
        if image is None:
            break
        reason = FEATURE_REASONS[work.reason]
        name = f"kolumna {work.column} ({work.label}, {work.page})"
        if work.reason == "check":
            # Odrzucona zapisana grafika powstaje od nowa, jak nowa kolumna.
            calls = [estimator.call("image_reference", image, 0, feature_tries, work.quality)]
            if vision is not None:
                calls.append(estimator.call("vision", vision, 1, 1 + feature_tries))
        else:
            calls = [estimator.call("image_reference", image, 1, feature_tries, work.quality)]
            if vision is not None:
                calls.append(estimator.call("vision", vision, 1, feature_tries))
        items.append(PlanItem(name=name, reason=reason, calls=calls))
    return items


def total_calls(items: Sequence[PlanItem]) -> dict[CallKind, tuple[int, int]]:
    """Liczba wywołań według rodzaju: (bez ponowień, z ponowieniami)."""
    totals: dict[CallKind, tuple[int, int]] = {}
    for item in items:
        for call in item.calls:
            count, top = totals.get(call.kind, (0, 0))
            totals[call.kind] = (count + call.count, top + call.max_count)
    return totals
