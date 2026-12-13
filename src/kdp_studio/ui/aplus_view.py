"""Podgląd A+ Content ułożony jak na stronie produktu (FR-25, UI-7), bez Streamlita.

`aplus.html` (FR-24) to ściąga z przyciskami kopiowania. Ten podgląd pokazuje moduły tak, jak
złoży je Amazon: na komputerze do 970 px szerokości, nakładka z tekstem na obrazie i kolumny
obok siebie; na telefonie tekst nakładki pod obrazem i kolumny jedna pod drugą. Teksty są
z `aplus/texts.yaml` (także poprawki sprzed kolejnego kroku A+), grafiki z ostatniego kroku.
"""

from __future__ import annotations

import html
from pathlib import Path

from kdp_studio.pipeline.aplus_models import (
    BANNERS,
    AplusCopy,
    AplusInfo,
    AplusModuleInfo,
    HeaderCopy,
    OverlayCopy,
    alt_key,
)
from kdp_studio.ui.media import inline_images

DESKTOP_PX = 970  # szerokość modułów A+ na stronie produktu
PHONE_PX = 390

STYLE = """
body { margin: 0; font: 14px/1.5 Arial, sans-serif; color: #0f1111; background: #fff; }
main { max-width: %(width)dpx; margin: 0 auto; padding: 12px; }
section { margin: 0 0 28px; }
img { display: block; width: 100%%; height: auto; }
h3 { font-size: 20px; margin: 0 0 8px; }
h4 { font-size: 16px; margin: 10px 0 4px; }
p { margin: 0 0 8px; white-space: pre-wrap; }
.logo img { max-width: 600px; margin: 0 auto; }
.overlay { position: relative; }
.overlay .box { position: absolute; top: 8%%; bottom: 8%%; width: %(box)d%%; padding: 16px;
  box-sizing: border-box; background: rgba(255,255,255,.88); overflow: hidden; }
.overlay .box.right { right: 3%%; } .overlay .box.left { left: 3%%; }
.columns { display: flex; gap: 16px; }
.columns > div { flex: 1 1 0; }
table { border-collapse: collapse; width: 100%%; font-size: 13px; }
th, td { border-top: 1px solid #ddd; padding: 6px; text-align: center; vertical-align: top; }
th img { max-width: 120px; margin: 0 auto 4px; }
.empty { color: #888; font-style: italic; }
body.phone .overlay .box { position: static; width: auto; background: none; padding: 8px 0 0; }
body.phone .columns { flex-direction: column; }
body.phone .chart { overflow-x: auto; }
body.phone table { width: auto; min-width: 100%%; }
"""


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _img(path: str, alt: str) -> str:
    return f'<img src="{_esc(path)}" alt="{_esc(alt)}">'


def _text(tag: str, text: str) -> str:
    return f"<{tag}>{_esc(text)}</{tag}>" if text.strip() else ""


def _header(module: AplusModuleInfo, copy: HeaderCopy, alt: str) -> str:
    image = _img(module.files[0].path, alt) if module.files else ""
    body = _text("h3", copy.headline) + image + _text("h4", copy.subheadline)
    return body + _text("p", copy.body)


def _overlay(module: AplusModuleInfo, copy: OverlayCopy, alt: str, side: str) -> str:
    items = "".join(f"<li>{_esc(item)}</li>" for item in copy.items)
    box = f'<div class="box {side}">{_text("h3", copy.headline)}<ol>{items}</ol></div>'
    image = _img(module.files[0].path, alt) if module.files else ""
    return f'<div class="overlay">{image}{box}</div>'


def _features(module: AplusModuleInfo, copy: AplusCopy) -> str:
    texts = copy.features
    columns = []
    for k, file in enumerate(module.files, start=1):
        column = texts.columns[k - 1] if texts and k <= len(texts.columns) else None
        parts = _img(file.path, copy.alt.get(alt_key("features", k), ""))
        if column is not None:
            parts += _text("h4", column.headline) + _text("p", column.body)
        columns.append(f"<div>{parts}</div>")
    headline = _text("h3", texts.headline) if texts else ""
    return f'{headline}<div class="columns">{"".join(columns)}</div>'


def _chart(module: AplusModuleInfo, info: AplusInfo, copy: AplusCopy) -> str:
    if not info.chart:
        return ""
    heads = []
    for k, column in enumerate(info.chart, start=1):
        file = module.files[k - 1] if k <= len(module.files) else None
        image = _img(file.path, copy.alt.get(alt_key("comparison", k), "")) if file else ""
        heads.append(f"<th>{image}{_esc(column.title)}</th>")
    labels = list(dict.fromkeys(label for column in info.chart for label in column.rows))
    rows = "".join(
        f"<tr><th>{_esc(label)}</th>"
        + "".join(f"<td>{_esc(column.rows.get(label, ''))}</td>" for column in info.chart)
        + "</tr>"
        for label in labels
    )
    return f'<div class="chart"><table><tr><th></th>{"".join(heads)}</tr>{rows}</table></div>'


def _module(module: AplusModuleInfo, info: AplusInfo, copy: AplusCopy, side: str) -> str:
    alt = copy.alt.get(alt_key(module.name), "")
    if module.skipped:
        return ""
    if module.name == "logo":
        return f'<div class="logo">{_img(module.files[0].path, alt)}</div>' if module.files else ""
    if module.name in ("header_fan", "header_pages"):
        return _header(module, getattr(copy, module.name) or HeaderCopy(), alt)
    if module.name in BANNERS:  # napisy są na obrazie, pola tekstowe zostają puste
        return _img(module.files[0].path, alt) if module.files else ""
    if module.name == "overlay_facts":
        return _overlay(module, copy.overlay_facts or OverlayCopy(), alt, side)
    if module.name == "features":
        return _features(module, copy)
    if module.name == "comparison":
        return _chart(module, info, copy)
    return ""


def editor_page(
    info: AplusInfo,
    copy: AplusCopy,
    book_dir: Path,
    *,
    phone: bool,
    text_side: str = "right",
    text_width: float = 0.33,
) -> str:
    """Cała strona podglądu z grafikami wpisanymi jako `data:` (ramka nie zna katalogu)."""
    style = STYLE % {"width": DESKTOP_PX, "box": round(text_width * 100)}
    sections = [_module(module, info, copy, text_side) for module in info.modules]
    body = "".join(f"<section>{part}</section>" for part in sections if part)
    if not body:
        body = '<p class="empty">Brak modułów do pokazania.</p>'
    page = (
        '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<style>{style}</style></head>"
        f'<body class="{"phone" if phone else "desktop"}"><main>{body}</main></body></html>'
    )
    return inline_images(page, book_dir)
