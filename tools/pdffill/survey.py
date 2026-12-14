"""Form map: the exact `fields` keys a flat PDF accepts.

The filler matches keys to printed labels, so the cheapest way to use it is
to ask for the map first: one call, no geometry dumping, no guessing label
text. `form_slots` returns one record per blank; `form_map` renders it as the
report the model reads; `closest_keys` suggests a correction for a key that
does not match any blank.

Placement itself lives in `__init__`; this module only reads.
"""
from __future__ import annotations

import difflib
import re

from .geometry import TICK, boxes, rows, rules, slots_of_word

__all__ = ["form_slots", "form_map", "closest_keys"]

_MAX_WORDS = 6      # words kept from a label with no colon
_SEG_WORDS = 5      # words kept from a colon-ended label segment
_NEAR_COLON = 4     # a colon label must end this close to its blank
_USELESS_TICKS = {"yes", "no", "x", "n a", "none"}


# --------------------------------------------------------------------------- #
# label -> key
# --------------------------------------------------------------------------- #

def _clean(words, keep="last") -> str | None:
    """Lowercase key from words, punctuation dropped, spacing collapsed."""
    if not words:
        return None
    if keep == "first":
        words = words[:_MAX_WORDS]
    else:
        words = words[-_MAX_WORDS:]
    text = " ".join(w[4] for w in words)
    # apostrophes are removed, not split: 'Child's' must yield the same token
    # the filler matches ('childs'), or every key with an apostrophe would miss
    text = re.sub(r"['\u2018\u2019]", "", text)
    text = re.sub(r"[^A-Za-z0-9 ]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip(" :;,-").lower()
    return text or None


def _label_key(words, keep="last", colon="near") -> str | None:
    """Deterministic key from the words of a label.

    ``colon="near"`` is for text left of a blank: a colon that ends close to
    the blank ends the label ("Child's Name: Date of ..." -> "child's
    name"), while a distant colon belongs to another cell. ``colon="first"``
    is for text printed inside a rule, where the label starts the cell
    ("Stop Date: (up to 12 months...)" -> "stop date").
    """
    if not words:
        return None
    if colon == "first":
        for i, w in enumerate(words):
            if w[4].rstrip().endswith(":"):
                return _clean(words[:i + 1], keep)
        return _clean(words, keep)
    cut = None
    for i, w in enumerate(words):
        if w[4].rstrip().endswith(":"):
            cut = i
    if cut is not None and len(words) - 1 - cut <= _NEAR_COLON:
        # take the segment after the previous colon, so an earlier cell on the
        # same row (or a printed value) does not end up in the key
        start = 0
        for i in range(cut - 1, -1, -1):
            if words[i][4].rstrip().endswith(":"):
                start = i + 1
                break
        seg = words[start:cut + 1] if start else words[:cut + 1]
        return _clean(seg[-_SEG_WORDS:], keep)
    return _clean(words, keep)


def _row_slots(row) -> list[tuple[str, tuple]]:
    """(key, slot) for every underscore blank in one row."""
    out, ctx = [], []
    for w in row:
        sls = slots_of_word(w)
        if sls:
            key = _label_key(ctx)
            for sl in sls:
                if key:
                    out.append((key, sl))
            ctx = []
        else:
            ctx.append(w)
    return out


def _tick_slots(row) -> list[tuple[str, tuple]]:
    """(key, center) for every ☐ glyph or [ ] pair in one row."""
    out = []
    for i, w in enumerate(row):
        sym = w[4].strip()
        if sym == "[":
            close = next((row[j] for j in range(i + 1, len(row))
                          if row[j][4].strip() == "]"), None)
            if close is None:
                continue
            center = ((w[2] + close[0]) / 2, (w[1] + w[3]) / 2)
            rest = row[i + 1:]
        elif sym == TICK:
            center = ((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)
            rest = row[i + 1:]
        else:
            continue
        # option text stops at the next box on the row
        opts = []
        for o in rest:
            if o[4].strip() in ("[", TICK, "]"):
                if opts:
                    break
                continue
            opts.append(o)
        key = _clean(opts, keep="first")
        if key and key not in _USELESS_TICKS:
            out.append((key, center))
    return out


def _rule_words(row_list, ru) -> tuple[list, list]:
    """(words inside the rule, words left of it) on the rule's own text row."""
    cy = (ru[2] + ru[3]) / 2
    inside, left = [], []
    for r in row_list:
        for w in r:
            if not (cy - 8 <= w[1] <= cy + 10):
                continue
            if w[0] >= ru[0] - 4 and w[2] <= ru[1] + 4:
                inside.append(w)
            elif w[2] <= ru[0] + 2:
                left.append(w)
    return inside, left


def _has_colon(words) -> bool:
    return any(w[4].rstrip().endswith(":") for w in words)


def _box_around(box_list, ru):
    """Smallest drawn box that strictly encloses the rule, if any."""
    hits = [b for b in box_list
            if b[0] + 2 < ru[0] and ru[1] < b[2] - 2
            and b[1] + 1 < ru[2] and ru[3] < b[3] - 1]
    if not hits:
        return None
    return min(hits, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))


def _slash_box_key(box, row_list, ru):
    """Key of a small box whose slash row sits on the rule.

    A date box prints its label above a line of standalone '/' glyphs, e.g.
    'Expiration Date:' over '___ / ___ / ___'. The slashes need no other text
    on their row, or an inline '/' in a label ('Staff / Director') would look
    like a date.
    """
    if box is None:
        return None
    bx = box
    sl = [w for r in row_list for w in r
          if w[4].strip() == "/"
          and bx[0] <= w[0] and w[2] <= bx[2]
          and ru[0] - 3 <= w[0] <= ru[1] + 3
          and w[3] >= ru[2] - 14 and w[1] <= ru[2] + 2]
    if not sl:
        return None
    for w in sl:
        row = next((r for r in row_list if w in r), None)
        if row and any(t[4].strip() != "/" for t in row):
            return None  # slash inside a text line, not a date box
    top = min(w[1] for w in sl)
    label = [w for r in row_list for w in r
             if bx[0] <= w[0] and w[2] <= bx[2]
             and w[3] <= top + 4 and w[3] >= top - 10
             and re.search(r"[A-Za-z0-9]", w[4])]
    label.sort(key=lambda w: (w[1], w[0]))
    if not _has_colon(label):
        return None
    return _label_key(label, colon="near")


def _rule_slots(page, row_list) -> list[tuple[str, tuple]]:
    """(key, rect) for every rule that carries an inline label.

    Text printed inside the rule labels a cell; text immediately left of it
    labels the blank that follows. A rule with no nearby label (a section
    divider, a table edge) is not a blank and is skipped.
    """
    out = []
    box_list = boxes(page)
    for ru in rules(page):
        if ru[2] < 30 or ru[3] > page.rect.height - 30:
            continue  # page border
        inside, left = _rule_words(row_list, ru)
        box_key = _slash_box_key(_box_around(box_list, ru), row_list, ru)
        if box_key:
            # a label above its own slash line beats text beside the rule
            # (the expiry box sits in the sunscreen row, whose left label
            # would otherwise take the key)
            key = box_key
        # a colon label is a real label; prefer it over a stray neighbour
        elif inside and _label_key(inside, colon="first") and \
                (_has_colon(inside) or not _has_colon(left)):
            key = _label_key(inside, colon="first")
        elif left and _label_key(left, colon="first"):
            key = _label_key(left, colon="first")
        elif inside:
            key = _label_key(inside)
        else:
            continue
        if not key or re.fullmatch(r"[\d\s/]+", key):
            continue
        wide = ru[1] - ru[0] > page.rect.width * 0.55
        if wide and len(key.split()) >= 5:
            continue  # section or table header, not a blank
        if " " not in key and len(key) < 10 and ru[1] - ru[0] < 120:
            continue  # narrow cell, not a blank
        out.append((key, ru))
    return out


# --------------------------------------------------------------------------- #
# public
# --------------------------------------------------------------------------- #

def form_slots(doc) -> list[dict]:
    """Every blank a flat PDF offers, in reading order.

    One record per key: {"key", "kind": blank|line|tick, "rect": (x0,y0,x1,y1)}.
    Ticks carry a zero-size rect at their center. Duplicate keys are merged,
    keeping the widest blank, because the filler places one value per key.
    """
    found: dict[str, dict] = {}
    for page in doc:
        row_list = rows(page)
        candidates = []  # (key, kind, rect)
        for r in row_list:
            for key, (x0, x1, y0, y1) in _row_slots(r):
                candidates.append((key, "blank", (x0, y0, x1, y1)))
            for key, (cx, cy) in _tick_slots(r):
                candidates.append((key, "tick", (cx, cy, cx, cy)))
        for key, ru in _rule_slots(page, row_list):
            candidates.append((key, "line", (ru[0], ru[2], ru[1], ru[3])))

        for key, kind, rect in candidates:
            prev = found.get(key)
            if prev is None:
                found[key] = {"key": key, "kind": kind, "rect": rect}
                continue
            wide = (rect[2] - rect[0]) > (prev["rect"][2] - prev["rect"][0])
            if kind != "tick" and wide:
                found[key] = {"key": key, "kind": kind, "rect": rect}
    return list(found.values())


def form_map(doc, path: str = "") -> str:
    """Render the form map as the report text returned to the model."""
    slots = form_slots(doc)
    pages = len(doc)
    head = f"form map: {path + ', ' if path else ''}{pages} page{'s' if pages != 1 else ''}"
    if not slots:
        return (f"{head}: no blanks found. If this PDF has real form fields, "
                "pass the AcroForm field names instead; otherwise there is "
                "nothing to fill.")
    lines = [f"{head}, {len(slots)} keys",
             "pass these strings as `fields` keys; each value prints in the blank shown"]
    for s in slots:
        x0, y0, x1, y1 = s["rect"]
        if s["kind"] == "tick":
            where = f"y={y0:.0f}"
            hint = "tick"
        else:
            where = f"y={y0:.0f}  x={x0:.0f}-{x1:.0f}"
            hint = "line" if s["kind"] == "line" else "blank"
        lines.append(f'  "{s["key"]}" {hint:<6} {where}')
    if any(s["kind"] == "tick" for s in slots):
        lines.append("tick keys take a yes/no value; all other keys take text")
    return "\n".join(lines)


def closest_keys(keys: list[str], key: str, n: int = 2) -> list[str]:
    """Keys that a missing key probably meant, for the report's `did you mean`."""
    keys = list(keys)
    hit = difflib.get_close_matches(key.lower(), [k.lower() for k in keys],
                                    n=n, cutoff=0.45)
    hit = [next(k for k in keys if k.lower() == h) for h in hit]
    if hit:
        return hit
    want = set(re.findall(r"[a-z0-9]+", key.lower()))
    if not want:
        return []
    scored = sorted(keys, key=lambda k: -len(want & set(re.findall(r"[a-z0-9]+", k))))
    return [k for k in scored[:n] if want & set(re.findall(r"[a-z0-9]+", k))]
