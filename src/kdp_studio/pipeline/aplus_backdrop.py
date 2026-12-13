"""FR-24, układ `banners` (#131): tło banerów z modelu obrazu, jedno wywołanie na książkę.

Tło pokazuje puste miejsce w temacie książki; napisy, okładkę i strony rysuje na nim program
(`aplus_banners`). Plik `aplus/raw/background.png` zostaje, dopóki nie zmieni się prompt, model
albo jakość; usunięcie pliku daje nowe tło. Z kontrolą (`--qa`) odrzucone tło powstaje ponownie.
Bez dobrego tła banery mają jednolity kolor, jak mockupy układu `classic`.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from PIL import Image

from kdp_studio.characters import image_anchors, without_names
from kdp_studio.config import AppConfig
from kdp_studio.models import BookIdeas
from kdp_studio.pipeline.aplus_images import HEADER_SIZE
from kdp_studio.pipeline.aplus_models import AplusBackdrop
from kdp_studio.pipeline.aplus_qa import BackdropQAResult, check_backdrop
from kdp_studio.pipeline.cost import CostTracker
from kdp_studio.pipeline.cover_front import model_aspect
from kdp_studio.pipeline.manifest import Manifest
from kdp_studio.pipeline.output import write_bytes_atomic
from kdp_studio.providers.base import (
    ImageProvider,
    ImageRequest,
    ProviderError,
    VisionProvider,
)

BACKDROP_FILE = "aplus/raw/background.png"  # względem katalogu książki
REJECTED_DIR = "aplus/rejected"
MAX_SETTINGS = 2  # ile najczęstszych miejsc akcji trafia do promptu
# Stałe zakazy są w kodzie, nie w ustawieniach: tło nie może udawać produktu ani mieć napisów.
BACKDROP_RULES = (
    " One single continuous scene in a horizontal format that fills the whole picture, without "
    "a frame or a border. The middle and the upper part are calm and plain, with soft, even "
    "colors and little detail, because headlines and pictures will be placed on top; small "
    "themed decorations stand only near the side edges and at the bottom. No people, no hands, "
    "no animals, no characters, no faces. No books, no sheets of paper, no coloring pages, no "
    "black-and-white line art, no crayons or pencils. No text, no letters, no numbers, no signs "
    "with writing, no logos, no brand marks, no watermarks."
)
BackdropWork = Literal["new", "check"]


@dataclass
class BackdropResult:
    entry: AplusBackdrop | None = None  # None: jednolite tło
    warnings: list[str] = field(default_factory=list)
    budget_exceeded: bool = False


@dataclass
class BackdropMaker:
    book_dir: Path
    manifest: Manifest
    ideas: BookIdeas
    config: AppConfig
    quality: str
    qa: bool
    saved_only: bool = False  # FR-29: tylko zapisane tło, bez modeli
    image_provider: ImageProvider | None = None
    vision: VisionProvider | None = None
    costs: CostTracker | None = None
    log: Callable[[str], None] = print

    # --- Prompt ---

    def theme(self) -> str:
        """Motywy i tytuł książki, bez imion bohaterów (FR-27) i bez słowa „kolorowanka”
        w języku rynku: na tle nie ma być żadnej książki."""
        characters = self.manifest.input.characters or []
        parts = image_anchors(self.ideas.theme_anchors, characters)
        market = self.config.markets.markets[self.manifest.input.market]
        title = without_names(self.ideas.book.title, characters)
        title = re.sub(re.escape(market.terms.coloring_book), "", title, flags=re.IGNORECASE)
        return ", ".join([*parts, " ".join(title.split()).strip(" :,–-")]).strip(", ")

    def setting(self) -> str:
        """Najczęstsze miejsca akcji stron książki."""
        by_id = {idea.id: idea for idea in self.ideas.pages}
        characters = self.manifest.input.characters or []
        shown = [by_id[p.idea_id] for p in self.manifest.pages if p.idea_id in by_id]
        counts = Counter(
            without_names(idea.setting, characters).strip() for idea in shown if idea.setting
        )
        counts.pop("", None)
        places = [place for place, _ in counts.most_common(MAX_SETTINGS)]
        return " or ".join(places) or "a place that suits the theme"

    def prompt(self) -> str:
        template = self.config.settings.aplus.banners.background_prompt
        return template.format(theme=self.theme(), setting=self.setting()).strip() + BACKDROP_RULES

    # --- Zapisane tło ---

    def _sha(self, quality: str) -> str:
        parts = [self.prompt(), self.config.settings.models.image, quality]
        return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()

    def adopted(self, entry: AplusBackdrop) -> AplusBackdrop:
        """Tło skopiowane z innej książki (FR-29): hash z promptem tej książki, bo tytuł w innym
        języku nie jest powodem, żeby zapłacić za nowe."""
        return entry.model_copy(update={"inputs_sha256": self._sha(entry.quality)})

    def _cached(self) -> AplusBackdrop | None:
        info = self.manifest.aplus
        entry = info.banners.backdrop if info is not None and info.banners is not None else None
        if entry is None or not (self.book_dir / entry.raw).is_file():
            return None
        return entry if self.saved_only or entry.inputs_sha256 == self._sha(self.quality) else None

    def work(self) -> BackdropWork | None:
        """Co trzeba zrobić modelem: nowe tło, kontrola zapisanego albo nic."""
        cached = self._cached()
        if self.saved_only:
            return None
        if cached is None:
            return "new"
        return "check" if self.qa and cached.qa is None else None

    def tries(self) -> int:
        """Najwięcej prób: z kontrolą ponowienia po odrzuceniu, jak grafiki kolumn."""
        return 1 + (self.config.settings.aplus.features.qa_max_retries if self.qa else 0)

    # --- Wykonanie ---

    def make(self) -> BackdropResult:
        """Zapisane albo nowe tło. Błąd krytyczny dostawcy przerywa krok, pozostałe i limit
        kosztu dają jednolite tło z ostrzeżeniem."""
        result = BackdropResult()
        fallback = "tło banerów: jednolity kolor zamiast grafiki z modelu"
        cached = self._cached()
        work = self.work()
        if work is None:
            if cached is None:
                result.warnings.append(f"{fallback} (brak zapisanego tła)")
            result.entry = cached
            return result
        try:
            if work == "check" and cached is not None:
                verdict = self._check(self.book_dir / cached.raw)
                if verdict.passed:
                    result.entry = cached.model_copy(update={"qa": verdict})
                    return result
                self.log(f"Kontrola odrzuciła zapisane tło banerów ({verdict.summary()})")
                self._reject(self.book_dir / cached.raw)
            self._generate(result, fallback)
        except ProviderError as e:
            if e.fatal:
                raise
            result.warnings.append(f"{fallback} ({e})")
        return result

    def _generate(self, result: BackdropResult, fallback: str) -> None:
        provider = self.image_provider
        assert provider is not None
        prompt = self.prompt()
        aspect = model_aspect(HEADER_SIZE, provider.supported_aspects())
        raw = self.book_dir / BACKDROP_FILE
        fresh = raw.with_name("background_new.png")
        last = ""
        for attempt in range(1, self.tries() + 1):
            if self.costs is not None and self.costs.over_budget():
                result.budget_exceeded = True
                result.warnings.append(f"{fallback} (przekroczony limit kosztu)")
                return
            self.log(
                f"Tło banerów ({provider.name}, {provider.model})"
                + (f", próba {attempt}" if attempt > 1 else "")
                + "…"
            )
            image = provider.generate(
                ImageRequest(prompt=prompt, aspect=aspect, quality=self.quality)
            )
            if self.costs is not None:
                self.costs.add("images", provider.model, image.usage)
            # Pod właściwą nazwą tylko sprawdzone tło: po przerwanym kroku wpis w manifeście
            # (z wynikiem kontroli) nie może wskazywać niesprawdzonego pliku.
            fresh.parent.mkdir(parents=True, exist_ok=True)
            write_bytes_atomic(fresh, image.png_bytes)
            verdict = None
            if self.qa:
                verdict = self._check(fresh)
                if not verdict.passed:
                    last = verdict.summary()
                    self.log(f"Kontrola odrzuciła tło banerów ({last})")
                    self._reject(fresh)
                    continue
            fresh.replace(raw)
            result.entry = AplusBackdrop(
                prompt=prompt,
                raw=BACKDROP_FILE,
                inputs_sha256=self._sha(self.quality),
                model=provider.model,
                quality=self.quality,
                attempts=attempt,
                qa=verdict,
            )
            return
        result.warnings.append(
            f"{fallback} (kontrola odrzuciła wszystkie próby: {self.tries()}; ostatnio: {last}; "
            f"odrzucone w {REJECTED_DIR}/)"
        )

    def _check(self, raw: Path) -> BackdropQAResult:
        vision = self.vision
        assert vision is not None
        with Image.open(raw) as image:
            result, usage = check_backdrop(vision, image, self.theme(), self.setting())
        if self.costs is not None:
            self.costs.add("qa", vision.model, usage)
        return result

    def _reject(self, raw: Path) -> None:
        """Odrzucone tło do `aplus/rejected/background_tryN.png`, bez nadpisywania."""
        folder = self.book_dir / REJECTED_DIR
        folder.mkdir(parents=True, exist_ok=True)
        number = 1
        while (target := folder / f"background_try{number}.png").exists():
            number += 1
        raw.replace(target)
