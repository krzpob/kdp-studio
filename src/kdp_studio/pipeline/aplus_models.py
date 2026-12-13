"""FR-24: dane A+ Content wspólne dla tekstów, podglądu i manifestu (bez zależności od nich)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from kdp_studio.config import AplusLayout
from kdp_studio.pipeline.aplus_qa import BackdropQAResult, FeatureQAResult

# Moduły edytora A+ (nazwy jak w edytorze, sprawdzone 24.11.2026) dla nazw z `aplus.modules`.
EDITOR_MODULES: dict[str, str] = {
    "logo": "Standard Company Logo",
    "header_fan": "Standard Image Header With Text",
    "header_pages": "Standard Image Header With Text",
    "overlay_facts": "Standard Image with Dark/Light Overlay",
    "features": "Standard Three Images & Text",
    "comparison": "Standard Comparison Chart",
    "banner_cover": "Standard Image Header With Text",
    "banner_colored": "Standard Image Header With Text",
    "banner_pages": "Standard Image Header With Text",
}
# Układ `banners` (#131): moduły w stałej kolejności; puste pola tekstu, napisy są na obrazie.
BANNERS = ("banner_cover", "banner_colored", "banner_pages")
BANNER_MODULES = ("logo", *BANNERS, "comparison")
FOUR_COLUMNS = "Standard Four Images & Text"


class _Copy(BaseModel):
    model_config = ConfigDict(extra="forbid")


class HeaderCopy(_Copy):
    """Standard Image Header With Text: nagłówek nad obrazem, nagłówek i tekst pod nim."""

    headline: str = ""
    subheadline: str = ""
    body: str = ""


class OverlayCopy(_Copy):
    """Nakładka: nagłówek i fakty z manifestu jako lista numerowana (wiersz = punkt)."""

    headline: str = ""
    items: list[str] = []


class ColumnCopy(_Copy):
    headline: str = ""
    body: str = ""


class FeaturesCopy(_Copy):
    headline: str = ""
    columns: list[ColumnCopy] = []


class BannerCopy(_Copy):
    """Napisy na banerze (układ `banners`): hasło i wiersz pod nim. Na banerze okładki pod hasłem
    stoi zdanie z liczbą kolorowanek i wiekiem, które składa program, jak fakty nakładki."""

    headline: str = ""
    subheadline: str = ""


class AplusCopy(_Copy):
    """Teksty pól modułów, zapisywane w `aplus/texts.yaml`; ręczne poprawki zostają."""

    header_fan: HeaderCopy | None = None
    header_pages: HeaderCopy | None = None
    overlay_facts: OverlayCopy | None = None
    features: FeaturesCopy | None = None
    banner_cover: BannerCopy | None = None
    banner_colored: BannerCopy | None = None
    banner_pages: BannerCopy | None = None
    # Tekst alternatywny grafik według `alt_key()`: header_fan, features_2, chart_1…
    alt: dict[str, str] = {}


def alt_key(module: str, index: int = 1) -> str:
    """Klucz tekstu alternatywnego grafiki: nazwa modułu, a dla kolumn i tabeli z numerem."""
    if module == "features":
        return f"features_{index}"
    if module == "comparison":
        return f"chart_{index}"
    return module


class ChartColumn(_Copy):
    """Kolumna tabeli porównawczej: książka z własnego konta KDP i jej cechy z manifestu."""

    asin: str | None = None  # None: ta książka, jeszcze bez ASIN
    book: str
    title: str
    rows: dict[str, str]  # etykieta wiersza (język rynku) → wartość


class AplusFileInfo(_Copy):
    path: str  # względem katalogu książki
    width: int
    height: int
    bytes: int


class AplusModuleInfo(_Copy):
    name: str  # klucz z `aplus.modules`
    editor: str  # nazwa modułu w edytorze A+
    files: list[AplusFileInfo] = []
    pages: list[str] = []  # strony książki użyte w grafice
    skipped: str | None = None  # dlaczego moduł wypadł (np. brak banera)
    error: str | None = None  # układ banners: dlaczego baner nie powstał (kod 2)


class AplusBackgroundInfo(_Copy):
    name: str
    rgb: tuple[int, int, int]
    delta_e: float
    darkened_steps: int = 0
    scores: dict[str, float] = {}


class AplusColorPage(_Copy):
    """Pokolorowana strona z modelu obrazu (`--color-page`)."""

    page: str
    prompt: str
    raw: str  # aplus/raw/<strona>_color.png
    page_sha256: str  # z jakiej strony powstała
    model: str
    quality: str


class AplusFeatureImage(_Copy):
    """Grafika kolumny z modelu obrazu (motyw z profilu wieku, `aplus.features.source`)."""

    column: int  # od 1
    theme: str  # klucz motywu z aplus_features
    page: str  # strona książki w referencji
    prompt: str
    raw: str  # aplus/raw/features_<kolumna>.png
    inputs_sha256: str  # prompt, strona, model, jakość: inny = nowa grafika
    model: str
    quality: str
    attempts: int = 1  # próby z odrzuconymi przez kontrolę
    qa: FeatureQAResult | None = None  # None: bez kontroli (aplus --no-qa)


class AplusBackdrop(_Copy):
    """Tło banerów z modelu obrazu: jedno na książkę, trzy różne wycinki (układ `banners`)."""

    prompt: str
    raw: str  # aplus/raw/background.png
    inputs_sha256: str  # prompt, model, jakość: inny = nowe tło
    model: str
    quality: str
    attempts: int = 1  # próby z odrzuconymi przez kontrolę
    qa: BackdropQAResult | None = None  # None: bez kontroli (aplus --no-qa)


class AplusBannersInfo(_Copy):
    """Płatne grafiki układu `banners`. Zostają w manifeście także po przejściu na `classic`,
    żeby powrót nie kosztował drugi raz."""

    backdrop: AplusBackdrop | None = None
    color_page: AplusColorPage | None = None  # strona z banera „przed i po”


class AplusInfo(_Copy):
    """Wpis `aplus` w manifeście (FR-24). W układzie `banners` pola `color_page`
    i `feature_images` trzymają grafiki z modelu układu `classic`, i odwrotnie `banners`."""

    layout: AplusLayout = "classic"
    status: Literal["ok", "partial", "failed"] = "ok"
    created_at: str
    modules: list[AplusModuleInfo]
    background: AplusBackgroundInfo | None = None
    texts_file: str = "aplus/texts.yaml"
    texts: AplusCopy = Field(default_factory=AplusCopy)
    texts_sha256: str | None = None  # pliku zapisanego przez program: inny = poprawiony ręcznie
    texts_inputs_sha256: str | None = None  # metadanych i faktów: inny = nowe teksty
    texts_edited: bool = False
    images_sha256: str | None = None  # okładki, stron i ustawień: inny = nowe grafiki
    chart: list[ChartColumn] = []
    color_page: AplusColorPage | None = None
    feature_images: list[AplusFeatureImage] = []
    banners: AplusBannersInfo | None = None
    preview: str = "aplus.html"
    warnings: list[str] = []
    cost_usd: float = 0.0
    error: str | None = None

    @property
    def module_errors(self) -> list[str]:
        """Banery, które nie powstały, z powodem."""
        return [f"{m.name}: {m.error}" for m in self.modules if m.error]
