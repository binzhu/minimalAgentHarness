"""Geometry reads of a PDF page: words, rules, boxes, underscore blanks.

Pure page -> numbers helpers. No placement policy lives here; the strategies
in `flat.py`-style code (see `__init__`) decide what to do with the numbers,
and `survey` turns them into the form map. Nothing here writes to the page.
"""
from __future__ import annotations

import re

RUN = re.compile(r"_{2,}")
TICK = "\u2610"  # the ballot-box glyph used by many printed forms


def norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def slots_of_word(w) -> list[tuple]:
    """Maximal underscore runs in one word, proportional across its bbox.

    Handles compound tokens like '(____)' and '_____-______' by splitting
    the word across its characters. Returns (x0, x1, ytop, ybot).
    """
    text = w[4]
    n = len(text)
    out = []
    for m in RUN.finditer(text):
        x0 = w[0] + (m.start() / n) * (w[2] - w[0])
        x1 = w[0] + (m.end() / n) * (w[2] - w[0])
        out.append((x0, x1, w[1], w[3]))
    return out


def rows(page):
    """Words grouped into visual rows by y band (one visual row can span
    several block/line groups)."""
    out = []
    for w in sorted(page.get_text("words"), key=lambda w: (w[1], w[0])):
        if out and abs(w[1] - out[-1][0][1]) < 4:
            out[-1].append(w)
        else:
            out.append([w])
    for r in out:
        r.sort(key=lambda w: w[0])
    return out


def rules(page):
    """Horizontal rules (thin, wide vector drawings) as (x0, x1, y0, y1, kind).

    kind is 'f' for filled fill-in rules and 's' for stroked lines. Forms
    use the two differently: filled rules are where side-by-side values go,
    while a stroked line with empty space above it (signature lines) takes
    the value above it instead.
    """
    out = []
    for dr in page.get_drawings():
        r = dr["rect"]
        if r.height < 3 and r.width > 30:
            out.append((r.x0, r.x1, r.y0, r.y1, dr["type"]))
    return out


def boxes(page):
    """Drawn enclosing boxes: wide/tall rects that are not rules."""
    out = []
    for dr in page.get_drawings():
        r = dr["rect"]
        if r.width > 40 and r.height > 15 and r.height >= 3:
            out.append((r.x0, r.y0, r.x1, r.y1))
    return out


def page_text(page):
    """(spans, placeholder-free rects) of everything already printed."""
    spans, rects = [], []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                t = s["text"].strip()
                spans.append((s["bbox"], t))
                if (t and "_" not in t and TICK not in t
                        and t not in ("/", "-", ".", "(", ")", ":")):
                    rects.append(page_rect(*s["bbox"]))
    return spans, rects


def page_rect(x0, y0, x1, y1):
    import pymupdf
    return pymupdf.Rect(x0, y0, x1, y1)


def clamp_to_box(rect, box_list, buffer):
    """Keep a text rect clearly inside any box that encloses it, with a
    buffer from the borders. Only shrinks; never moves off-target."""
    for bx0, by0, bx1, by1 in box_list:
        if bx0 <= rect.x0 and rect.x1 <= bx1 and by0 - 2 <= rect.y0 and rect.y1 <= by1 + 2:
            top = max(rect.y0, by0 + buffer)
            bottom = min(rect.y1, by1 - buffer)
            if top < bottom:
                return page_rect(rect.x0, top, rect.x1, bottom)
    return rect


def text_len(value, size):
    import pymupdf
    return pymupdf.get_text_length(value, fontname="helv", fontsize=size)


def size_range(start, stop, step=0.5):
    s = float(start)
    while s >= stop - 1e-9:
        yield s
        s -= step
