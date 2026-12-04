"""FR-04: prompty obrazu dla stron książki.

Prompt strony = opis sceny z FR-03 + wspólny blok stylu, identyczny dla wszystkich
stron książki (styl, wiek, format i stałe ograniczenia). Spójność serii zapewnia
ten wspólny blok, nie pamięć modelu: każda grafika to osobne wywołanie API (D4).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from kdp_studio.characters import without_names
from kdp_studio.config import AppConfig
from kdp_studio.models import (
    BookIdeas,
    BookPrompts,
    BookSpec,
    Character,
    PageIdea,
    PagePrompt,
)

# Lista ze specyfikacji (FR-04) sprzed FR-21: tylko dla książek, których manifest nie ma
# `logo_constraints`, żeby zmieniony hash promptu nie generował od nowa ich gotowych stron.
_PRE_FR21_CONSTRAINTS = (
    "black and white line art, coloring book page, single illustration, one scene, "
    "pure white background, closed outlines, no shading, no grayscale, no text, no grid, "
    "no multiple panels, no collage, no frame"
)
# FR-21: bez nazw do unikania (`not Grinch` przyciągałoby model do postaci).
LOGO_CONSTRAINTS = "no logos, no brand marks"
FIXED_CONSTRAINTS = f"{_PRE_FR21_CONSTRAINTS}, {LOGO_CONSTRAINTS}"
# FR-14: strona „This book belongs to…” to ramka wokół pustej tabliczki, więc bez „no frame”.
FRAME_CONSTRAINTS = FIXED_CONSTRAINTS.replace(", no frame", "")


def fixed_constraints(spec: BookSpec, frame: bool = False) -> str:
    """Stałe ograniczenia promptu książki: z FR-21 albo, dla starej książki, sprzed FR-21."""
    constraints = FIXED_CONSTRAINTS if spec.logo_constraints else _PRE_FR21_CONSTRAINTS
    return constraints.replace(", no frame", "") if frame else constraints


@dataclass(frozen=True)
class PromptBuilder:
    spec: BookSpec
    config: AppConfig

    @property
    def style_block(self) -> str:
        """Część promptu wspólna dla wszystkich stron książki."""
        return self.style_block_with(fixed_constraints(self.spec))

    @property
    def frame_style_block(self) -> str:
        """Blok stylu strony FR-14 (ramka wokół tabliczki), bez „no frame”."""
        return self.style_block_with(fixed_constraints(self.spec, frame=True))

    def style_block_with(self, constraints: str) -> str:
        """Blok stylu z podanymi stałymi ograniczeniami (FR-14 bez „no frame”)."""
        style = self.config.styles[self.spec.style]
        age = self.config.ages[self.spec.age]
        fmt = self.config.formats[self.spec.format]
        return (
            f"Style: {_sentence(style.prompt_fragment)}\n"
            f"Line work and detail: {_sentence(age.prompt_fragment)}\n"
            f"Composition: {_sentence(fmt.composition_hint)}\n"
            f"{characters_line(self.spec.characters)}"
            f"Requirements: {_sentence(constraints)}"
        )

    def page_prompt(self, idea: PageIdea) -> PagePrompt:
        return PagePrompt(
            idea_id=idea.id,
            prompt=f"Scene: {_sentence(without_names(idea.scene, self.spec.characters))}\n"
            f"{self.style_block}",
        )

    def build(self, ideas: BookIdeas) -> BookPrompts:
        """Prompty dla wszystkich pomysłów, także zapasowych (gotowe na ponowienie po QA)."""
        return BookPrompts(
            style_block=self.style_block,
            pages=[self.page_prompt(idea) for idea in ideas.pages],
        )


def characters_line(characters: Sequence[Character]) -> str:
    """Wygląd bohaterów (FR-27), taki sam na każdej stronie, bez imion i charakteru. Blok
    stylu mają też strony bez bohaterów, więc linia mówi, kiedy ich nie rysować."""
    if not characters:
        return ""
    looks = "; ".join(
        f"({i}) {_sentence(c.look).rstrip('.')}" for i, c in enumerate(characters, start=1)
    )
    return (
        "Characters: whenever the scene shows one of these characters, draw it exactly as "
        f"described, with the same outfit and distinguishing marks: {looks}. Do not add a "
        "character that the scene does not mention.\n"
    )


def _sentence(text: str) -> str:
    """Jedna linia zakończona kropką: składa białe znaki z YAML i nie dubluje kropki."""
    flat = " ".join(text.split()).rstrip(" .")
    return f"{flat}."


def with_article(noun: str) -> str:
    """„monster truck” → „a monster truck”; z przedimkiem zostaje bez zmian."""
    if noun.lower().startswith(("a ", "an ", "the ")):
        return noun
    return f"{'an' if noun[:1].lower() in 'aeiou' else 'a'} {noun}"


def instructions_composition(config: AppConfig, subject: str) -> str:
    """Scena ilustracji instrukcji z motywem książki (`{motif}`, `{subject}`)."""
    composition = " ".join(config.settings.instructions.composition.split()).rstrip(" .")
    return composition.format(subject=f"a friendly {subject}", motif=with_article(subject))
