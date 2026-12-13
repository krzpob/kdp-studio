"""FR-24: teksty pól modułów A+ Content (jedno wywołanie LLM) i ich kontrola w kodzie.

Zasady A+ (https://kdp.amazon.com/en_US/help/topic/G4WB7VPPEAREHAAD, sprawdzone 24.11.2026) są
ostrzejsze niż zasady opisu: zakazują nacisku czasem, świąt jako terminu albo okazji do zakupu,
przechwałek oraz cen i wezwań do zakupu. Model dostaje reguły w prompcie, a kod sprawdza teksty
listami z `config/markets.yaml` (`aplus_texts`): trafienie oznacza jedno ponowienie z uwagami,
potem ostrzeżenie. Fakty (liczba kolorowanek, druk, format) wstawia program z manifestu.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field

from pydantic import BaseModel, ConfigDict

from kdp_studio.config import (
    AplusBanned,
    AplusBannerLimits,
    AplusLimits,
    AppConfig,
    MarketProfile,
)
from kdp_studio.pipeline.aplus_models import (
    BANNERS,
    AplusCopy,
    BannerCopy,
    ColumnCopy,
    FeaturesCopy,
    HeaderCopy,
    OverlayCopy,
)
from kdp_studio.pipeline.listing import content_issues
from kdp_studio.providers.base import ProviderError, TextProvider, Usage

GROUP_LABELS = {
    "time": "nacisk czasem",
    "occasion": "święto jako termin albo okazja do zakupu",
    "claims": "przechwałka",
    "sales": "sprzedaż",
}


# --- Zakazane sformułowania -------------------------------------------------------------------


def _normalize(text: str) -> str:
    return text.replace("\u2019", "'").replace("\u2018", "'").casefold()


def _phrase(phrase: str) -> re.Pattern[str]:
    """Całe słowo albo fraza, bez rozróżniania wielkości liter; spacje jako dowolne odstępy.
    Myślnik łączy słowa: „screen-free” nie zawiera zakazanego „free”."""
    body = r"\s+".join(re.escape(part) for part in _normalize(phrase).split())
    return re.compile(rf"(?<![\w-]){body}(?![\w-])")


def _found(text: str, phrases: Iterable[str]) -> list[str]:
    return [p for p in phrases if _phrase(p).search(text)]


def _occasion(text: str, banned: AplusBanned) -> list[str]:
    """Nazwa święta tylko w pobliżu słowa terminu, zakupu albo prezentu („in time for Easter”,
    „perfect Christmas gift”). Święto jako temat („Christmas coloring book”) przechodzi."""
    occasion = banned.occasion
    hits = _found(text, occasion.phrases)
    for holiday in occasion.holidays:
        for match in _phrase(holiday).finditer(text):
            before = " ".join(re.findall(r"\S+", text[: match.start()])[-occasion.window :])
            after = " ".join(re.findall(r"\S+", text[match.end() :])[: occasion.window])
            for word in occasion.context:
                if _phrase(word).search(before) or _phrase(word).search(after):
                    hits.append(f"{holiday} + {word}")
                    break
    return hits


def banned_hits(texts: Iterable[str], banned: AplusBanned) -> list[str]:
    """Zakazane sformułowania w tekstach, opisane po polsku: „przechwałka: „best””."""
    text = _normalize(" \n ".join(texts))
    groups = {
        "time": _found(text, banned.time),
        "occasion": _occasion(text, banned),
        "claims": _found(text, banned.claims),
        "sales": _found(text, banned.sales),
    }
    return [
        f"{GROUP_LABELS[group]}: {', '.join(f'„{h}”' for h in dict.fromkeys(hits))}"
        for group, hits in groups.items()
        if hits
    ]


def banner_copies(copy: AplusCopy) -> list[tuple[str, BannerCopy]]:
    """Banery układu `banners`, które mają teksty, w kolejności modułów."""
    found = [(name, getattr(copy, name)) for name in BANNERS]
    return [(name, banner) for name, banner in found if banner is not None]


def copy_texts(copy: AplusCopy) -> list[str]:
    """Wszystkie teksty pól, w kolejności modułów, i teksty alternatywne grafik."""
    texts: list[str] = []
    for header in (copy.header_fan, copy.header_pages):
        if header is not None:
            texts += [header.headline, header.subheadline, header.body]
    if copy.overlay_facts is not None:
        texts += [copy.overlay_facts.headline, *copy.overlay_facts.items]
    if copy.features is not None:
        texts.append(copy.features.headline)
        for column in copy.features.columns:
            texts += [column.headline, column.body]
    for _, banner in banner_copies(copy):
        texts += [banner.headline, banner.subheadline]
    texts += copy.alt.values()
    return [t for t in texts if t]


def alt_issues(copy: AplusCopy, keys: Sequence[str]) -> list[str]:
    """Grafiki bez tekstu alternatywnego (A+ go wymaga) i powtórzone teksty."""
    issues: list[str] = []
    missing = [key for key in keys if not copy.alt.get(key, "").strip()]
    if missing:
        issues.append(f"brak tekstu alternatywnego: {', '.join(missing)}")
    seen: dict[str, str] = {}
    for key in keys:
        text = copy.alt.get(key, "").strip().casefold()
        if not text:
            continue
        if text in seen:
            issues.append(f"ten sam tekst alternatywny: {seen[text]} i {key}")
        else:
            seen[text] = key
    return issues


def copy_issues(copy: AplusCopy, banned: AplusBanned | None) -> list[str]:
    """Zakazane sformułowania A+ i treści niedozwolone w opisie (emoji, adresy, ceny)."""
    texts = copy_texts(copy)
    issues = banned_hits(texts, banned) if banned is not None else []
    return issues + content_issues(texts)


# --- Tekst alternatywny banerów ----------------------------------------------------------------


def banner_caption(banner: BannerCopy) -> str:
    """Napisy banera jako zdania: A+ nie pokazuje ich czytnikom ekranu inaczej niż tekstem
    alternatywnym, więc muszą się w nim znaleźć."""
    lines = [line.strip() for line in (banner.headline, banner.subheadline) if line.strip()]
    return " ".join(line if line[-1] in ".!?…" else f"{line}." for line in lines)


def banner_alt(banner: BannerCopy, what: str, limit: int) -> str:
    """Tekst alternatywny banera: najpierw napisy z obrazu, potem `what` (co widać), o ile się
    zmieści. Tekst, który ma już wszystkie napisy, zostaje bez zmian."""
    what = what.strip()
    if not missing_captions(banner, what):
        return what
    return clip(f"{banner_caption(banner)} {what}".strip(), limit)


def alt_description(banner: BannerCopy, alt: str) -> str:
    """Sam opis z `banner_alt()`, bez napisów (do tłumaczenia, FR-29)."""
    caption = banner_caption(banner)
    return alt[len(caption) :].strip() if caption and alt.startswith(caption) else alt.strip()


def missing_captions(banner: BannerCopy, alt: str) -> list[str]:
    """Napisy z obrazu, których nie ma w tekście alternatywnym."""

    def flat(text: str) -> str:
        return " ".join(_normalize(text).split())

    shown = flat(alt)
    return [
        line.strip()
        for line in (banner.headline, banner.subheadline)
        if flat(line) and flat(line) not in shown
    ]


def caption_issues(copy: AplusCopy) -> list[str]:
    """Banery, których tekst alternatywny nie ma napisów z obrazu (np. po ręcznej poprawce).
    Brak całego tekstu alternatywnego zgłasza `alt_issues()`."""
    return [
        f"tekst alternatywny {name} bez napisów z obrazu: "
        + ", ".join(f"„{line}”" for line in missing)
        for name, banner in banner_copies(copy)
        if (alt := copy.alt.get(name, "").strip()) and (missing := missing_captions(banner, alt))
    ]


# --- Limity znaków ---------------------------------------------------------------------------


def clip(text: str, limit: int) -> str:
    """Tekst skrócony do `limit` znaków na granicy słowa (bez wielokropka)."""
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    if space > limit // 2:
        cut = cut[:space]
    return cut.rstrip(" ,;:-–")


def overlay_body(items: Sequence[str]) -> str:
    """Tekst nakładki: punkty listy numerowanej, każdy w osobnym wierszu."""
    return "\n".join(items)


def apply_limits(
    copy: AplusCopy, limits: AplusLimits, banners: AplusBannerLimits
) -> tuple[AplusCopy, list[str]]:
    """Teksty przycięte do limitów edytora A+ i napisy do limitów banerów (`aplus.banners`),
    z ostrzeżeniem przy każdym przycięciu."""
    warnings: list[str] = []

    def fit(where: str, text: str, limit: int) -> str:
        clipped = clip(text, limit)
        if clipped != text.strip():
            warnings.append(f"{where}: {len(text)} znaków, przycięto do {limit}")
        return clipped

    data = copy.model_copy(deep=True)
    for name in ("header_fan", "header_pages"):
        header = getattr(data, name)
        if header is not None:
            setattr(
                data,
                name,
                HeaderCopy(
                    headline=fit(f"{name}.headline", header.headline, limits.header.headline),
                    subheadline=fit(
                        f"{name}.subheadline", header.subheadline, limits.header.headline
                    ),
                    body=fit(f"{name}.body", header.body, limits.header.body),
                ),
            )
    overlay = data.overlay_facts
    if overlay is not None:
        headline = fit("overlay_facts.headline", overlay.headline, limits.overlay.headline)
        items = list(overlay.items)
        while items and len(overlay_body(items)) > limits.overlay.body:
            dropped = items.pop()
            warnings.append(
                f"overlay_facts: fakty nie mieszczą się w {limits.overlay.body} znakach, "
                f"pominięto „{dropped}”"
            )
        data.overlay_facts = OverlayCopy(headline=headline, items=items)
    features = data.features
    if features is not None:
        data.features = FeaturesCopy(
            headline=fit("features.headline", features.headline, limits.columns.module_headline),
            columns=[
                ColumnCopy(
                    headline=fit(f"features.{i}.headline", c.headline, limits.columns.headline),
                    body=fit(f"features.{i}.body", c.body, limits.columns.body),
                )
                for i, c in enumerate(features.columns, start=1)
            ],
        )
    for name, banner in banner_copies(data):
        line = banner.subheadline
        if name != "banner_cover":  # zdanie na banerze okładki składa program
            line = fit(f"{name}.subheadline", line, banners.subheadline)
        headline = fit(f"{name}.headline", banner.headline, banners.headline)
        setattr(data, name, BannerCopy(headline=headline, subheadline=line))
    data.alt = {key: fit(f"alt.{key}", text, limits.alt_text) for key, text in data.alt.items()}
    return data, warnings


# --- Wywołanie LLM -----------------------------------------------------------------------------


class _Header(BaseModel):
    model_config = ConfigDict(extra="forbid")
    headline: str
    subheadline: str
    body: str


class _Column(BaseModel):
    model_config = ConfigDict(extra="forbid")
    headline: str
    body: str


class _Alt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    image: str
    text: str


class _AplusTexts(BaseModel):
    """Schemat odpowiedzi modelu: bez limitów (pilnuje ich kod, jak w FR-03)."""

    model_config = ConfigDict(extra="forbid")
    header: _Header
    pages_header: _Header
    overlay_headline: str
    features_headline: str
    columns: list[_Column]
    alt_texts: list[_Alt]


class _AplusBannerTexts(BaseModel):
    """Napisy układu `banners`. Zdanie z liczbą kolorowanek składa program, a napisy dopisuje
    do tekstów alternatywnych, więc `alt_texts` to same opisy obrazów."""

    model_config = ConfigDict(extra="forbid")
    cover_headline: str
    colored_headline: str
    pages_headline: str
    pages_subheadline: str
    alt_texts: list[_Alt]


SYSTEM = """You write the text fields of Amazon A+ Content modules for a printed coloring book.
A+ Content appears below the book description on the product page. Write in {language} for
{domain}. Use plain text only: no HTML, no Markdown, no emoji. Formatting is added later in the
A+ editor.

"""

# Zasady i limity pól: wspólne z tłumaczeniem tekstów na inny rynek (FR-29).
APLUS_RULES = """Amazon A+ rules (strict, a breach gets the content rejected):
- No time pressure or novelty: no words like "now", "new", "latest", "yet", "just released".
- No holidays or seasons as a date or a reason to buy: never "holiday gift", "Christmas gift",
  "stocking stuffer", "in time for Christmas", "before Easter", "holidays", "holiday season". A
  holiday may appear only as the subject of the pictures (e.g. "Christmas scenes with Santa and
  reindeer").
- No claims or awards: no "perfect", "ideal", "best", "ultimate", "must-have", "#1", "top-rated",
  "bestseller", no guarantees, no "recommended by", "approved", "tested". Never "the best gift
  for ...", "the perfect present for ...", "the best buy for ..." (any occasion: a holiday,
  a birthday, vacation). Saying plainly that the book can be a gift is fine, without a
  superlative and without a holiday.
- No prices, discounts, "free", "bonus", "buy now", "add to cart", shipping or Kindle.
- No references to customer reviews, ratings or other products.
- Describe only what the book really contains; do not invent page counts or features.
{banned}
Character limits (hard): header headline and subheadline {header_headline}, header body
{header_body}; overlay headline {overlay_headline}; features headline {columns_module};
column headline {column_headline}, column body {column_body}; alt text {alt_text}. Prefer short,
concrete texts: header body 1-2 sentences, column body 1-2 sentences.

Alt text: every image needs one. It is read aloud by screen readers, so describe what the image
shows in plain words, as you would to someone who cannot see it. No keyword lists, no selling,
the same A+ rules as above. Each alt text must differ from the others. Keep every alt text to
one short sentence of at most {alt_text} characters including spaces (about {alt_words} words):
longer texts are cut off."""

SYSTEM += APLUS_RULES

USER = """Book title: {title}
Subtitle: {subtitle}
Audience: {audience}
Book description: {description}
Facts shown elsewhere on the page (do not repeat them in the columns): {facts}

Fields to write:
- header: texts for an image of the book covers fanned out (headline above the image,
  subheadline and a short body below it). Can be minimal.
- pages_header: texts for an image of a few inside pages laid side by side.
- overlay_headline: a short headline for an overlay that lists the facts above.
- features_headline: the headline of a module with {columns} columns.
- columns: exactly {columns} columns, one per picture below, in this order. Each column
  shows the named picture; describe what the child or adult gets from it (benefit, level of
  difficulty for the age, calm screen-free fun), not a fact from the list above. When a
  column names a benefit, write that column about the benefit.
{scenes}
- alt_texts: one entry per image below, with its image id and the alt text.
{images}"""


BANNERS_USER = """Book title: {title}
Subtitle: {subtitle}
Audience: {audience}
Book description: {description}

The program draws these texts in big letters on three wide banners, so they must be very short,
catchy and easy to read on a phone. They replace the fields named in the rules above. Hard limits,
including spaces: each headline {headline} characters, the subheadline {subheadline}.

- cover_headline: the headline of the banner with the book cover. Below it the program writes
  "{sentence}", so do not repeat the number of pages or the age.
- colored_headline: the headline above the same page shown twice, as black-and-white line art on
  the left and colored in on the right.
- pages_headline: the headline above three inside pages of the book.
- pages_subheadline: one line under it that names two or three motifs these pages show.
{scenes}
- alt_texts: one entry per image below, with its image id. The program puts the texts drawn on the
  banner in front, so write only what the picture shows, in a few words: at most {alt_short}
  characters (image banner_colored: at most {alt_long}).
{images}"""


@dataclass(frozen=True)
class AplusTextResult:
    copy: AplusCopy
    usage: Usage
    attempts: int
    warnings: list[str] = field(default_factory=list)


def _banned_prompt(banned: AplusBanned | None) -> str:
    if banned is None:
        return ""
    words = [*banned.time, *banned.occasion.phrases, *banned.claims, *banned.sales]
    return "Never use these words or phrases: " + ", ".join(f'"{w}"' for w in words) + "."


def aplus_rule_args(limits: AplusLimits, banned: AplusBanned | None) -> dict[str, object]:
    """Wartości wstawiane do APLUS_RULES: zakazane słowa rynku i limity pól."""
    return dict(
        banned=_banned_prompt(banned),
        header_headline=limits.header.headline,
        header_body=limits.header.body,
        overlay_headline=limits.overlay.headline,
        columns_module=limits.columns.module_headline,
        column_headline=limits.columns.headline,
        column_body=limits.columns.body,
        alt_text=limits.alt_text,
        alt_words=limits.alt_text // 7,
    )


class AplusWriter:
    """Teksty modułów A+: jedno wywołanie, przy zakazanych sformułowaniach jedno ponowienie."""

    def __init__(self, provider: TextProvider, config: AppConfig) -> None:
        self.provider = provider
        self.config = config

    def write(
        self,
        market: MarketProfile,
        banned: AplusBanned | None,
        *,
        title: str,
        subtitle: str,
        description: str,
        audience: str,
        facts: Sequence[str],
        scenes: Sequence[str],
        images: Sequence[tuple[str, str]] = (),
    ) -> AplusTextResult:
        """`images`: (klucz `alt_key()`, co pokazuje grafika, po angielsku) dla tekstów
        alternatywnych."""
        limits = self.config.settings.aplus.limits
        system = SYSTEM.format(
            language=market.language, domain=market.domain, **aplus_rule_args(limits, banned)
        )
        user = USER.format(
            title=title,
            subtitle=subtitle,
            audience=audience,
            description=description,
            facts="; ".join(facts),
            columns=len(scenes),
            scenes="\n".join(f"Column {i}: {scene}" for i, scene in enumerate(scenes, start=1)),
            images="\n".join(f"Image {key}: {what}" for key, what in images),
        )
        usage = Usage()
        copy = AplusCopy()
        issues: list[str] = []
        attempts = 0
        for attempts in (1, 2):
            prompt = user
            if issues:
                prompt += (
                    "\n\nYour previous texts broke the A+ rules ("
                    + "; ".join(issues)
                    + "). Rewrite all fields without these words and phrases."
                )
            try:
                response, call_usage = self.provider.complete_json(system, prompt, _AplusTexts)
            except ProviderError:
                if attempts == 1 or not issues:
                    raise
                break  # ponowienie nieudane: zostają teksty z pierwszej próby z ostrzeżeniem
            usage += call_usage
            copy = _to_copy(response, facts, len(scenes), [key for key, _ in images])
            # Fakty wstawia program, więc ponowienie dotyczy tylko tekstów od modelu.
            model_part = copy.model_copy(update={"overlay_facts": None})
            issues = copy_issues(model_part, banned)
            if not issues:
                break
        warnings = [f"teksty A+: {issue}" for issue in issues]
        warnings += [f"fakty A+: {issue}" for issue in copy_issues(_facts_only(facts), banned)]
        if len(copy.features.columns if copy.features else []) != len(scenes):
            warnings.append(f"teksty A+: model dał inną liczbę kolumn niż {len(scenes)}")
        warnings += [f"teksty A+: {issue}" for issue in alt_issues(copy, [k for k, _ in images])]
        return AplusTextResult(copy=copy, usage=usage, attempts=attempts, warnings=warnings)

    def write_banners(
        self,
        market: MarketProfile,
        banned: AplusBanned | None,
        *,
        title: str,
        subtitle: str,
        description: str,
        audience: str,
        sentence: str,
        scenes: Sequence[str],
        images: Sequence[tuple[str, str]],
        check: Callable[[AplusCopy], list[str]],
    ) -> AplusTextResult:
        """Napisy układu `banners` (osobne, krótsze pytanie: prompt układu `classic` zostaje bez
        zmian). `sentence`: zdanie na banerze okładki, `scenes`: strony banera ze stronami,
        `check`: problemy, których nie widać w samych słowach (chronione nazwy, czcionka)."""
        settings = self.config.settings.aplus
        limits, sizes = settings.limits, settings.banners.limits
        system = SYSTEM.format(
            language=market.language, domain=market.domain, **aplus_rule_args(limits, banned)
        )
        user = BANNERS_USER.format(
            title=title,
            subtitle=subtitle,
            audience=audience,
            description=description,
            sentence=sentence,
            headline=sizes.headline,
            subheadline=sizes.subheadline,
            scenes="\n".join(f"  Page {i}: {scene}" for i, scene in enumerate(scenes, start=1)),
            images="\n".join(f"Image {key}: {what}" for key, what in images),
            alt_short=max(20, limits.alt_text - sizes.headline - sizes.subheadline - 4),
            alt_long=max(20, limits.alt_text - sizes.headline - 2),
        )
        usage = Usage()
        copy = AplusCopy()
        issues: list[str] = []
        attempts = 0
        for attempts in (1, 2):
            prompt = user
            if issues:
                prompt += (
                    "\n\nYour previous texts had these problems: "
                    + "; ".join(issues)
                    + ". Rewrite all fields without them."
                )
            try:
                response, call = self.provider.complete_json(system, prompt, _AplusBannerTexts)
            except ProviderError:
                if attempts == 1:
                    raise
                break  # ponowienie nieudane: zostają teksty z pierwszej próby z ostrzeżeniem
            usage += call
            keys = {key for key, _ in images}
            copy = AplusCopy(
                banner_cover=BannerCopy(headline=response.cover_headline.strip()),
                banner_colored=BannerCopy(headline=response.colored_headline.strip()),
                banner_pages=BannerCopy(
                    headline=response.pages_headline.strip(),
                    subheadline=response.pages_subheadline.strip(),
                ),
                alt={
                    a.image.strip(): a.text.strip()
                    for a in response.alt_texts
                    if a.image.strip() in keys and a.text.strip()
                },
            )
            issues = copy_issues(copy, banned) + check(copy) + _banner_issues(copy, sizes)
            if not issues:
                break
        copy, clipped = apply_limits(copy, limits, sizes)
        assert copy.banner_cover is not None
        copy.banner_cover.subheadline = sentence
        copy = with_captions(copy, limits)
        issues = copy_issues(copy, banned) + check(copy) + _banner_issues(copy, sizes)
        issues += alt_issues(copy, [key for key, _ in images])
        warnings = clipped + [f"teksty A+: {issue}" for issue in issues]
        return AplusTextResult(copy=copy, usage=usage, attempts=attempts, warnings=warnings)


def with_captions(copy: AplusCopy, limits: AplusLimits) -> AplusCopy:
    """Teksty z napisami banerów na początku ich tekstów alternatywnych."""
    alt = dict(copy.alt)
    for name, banner in banner_copies(copy):
        if text := banner_alt(banner, alt.get(name, ""), limits.alt_text):
            alt[name] = text
    return copy.model_copy(update={"alt": alt})


def _banner_issues(copy: AplusCopy, limits: AplusBannerLimits) -> list[str]:
    """Puste hasła i napisy za długie na baner: ucięte hasło wygląda jak błąd, więc model
    skraca je sam."""
    issues = []
    for name, banner in banner_copies(copy):
        if not banner.headline:
            issues.append(f"{name}: brak hasła")
        elif len(banner.headline) > limits.headline:
            issues.append(f"{name}: hasło ma {len(banner.headline)} znaków (do {limits.headline})")
        if len(banner.subheadline) > limits.subheadline:
            count = len(banner.subheadline)
            issues.append(f"{name}: podtytuł ma {count} znaków (do {limits.subheadline})")
    return issues


def _facts_only(facts: Sequence[str]) -> AplusCopy:
    return AplusCopy(overlay_facts=OverlayCopy(items=list(facts)))


def _to_copy(
    response: _AplusTexts, facts: Sequence[str], columns: int, alt_keys: Sequence[str]
) -> AplusCopy:
    def header(h: _Header) -> HeaderCopy:
        return HeaderCopy(
            headline=h.headline.strip(), subheadline=h.subheadline.strip(), body=h.body.strip()
        )

    cols = [ColumnCopy(headline=c.headline.strip(), body=c.body.strip()) for c in response.columns]
    cols = cols[:columns] + [ColumnCopy() for _ in range(columns - len(cols))]
    return AplusCopy(
        header_fan=header(response.header),
        header_pages=header(response.pages_header),
        overlay_facts=OverlayCopy(headline=response.overlay_headline.strip(), items=list(facts)),
        features=FeaturesCopy(headline=response.features_headline.strip(), columns=cols),
        # Tylko grafiki z listy: model mógłby dopisać id, którego nie ma.
        alt={
            a.image.strip(): a.text.strip()
            for a in response.alt_texts
            if a.image.strip() in alt_keys and a.text.strip()
        },
    )
