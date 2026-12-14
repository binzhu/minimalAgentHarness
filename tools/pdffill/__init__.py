"""pdf_fill: fill PDF forms conversationally.

Two PDF worlds, two strategies:

* **AcroForm** (the PDF has real form fields) — fill by field name. Exact.
* **Flat** (blanks are drawn lines/rules, no fields) — every placement is a
  **target rect** computed from page geometry, then handed to a single
  **fit_text** primitive that fits, wraps, shrinks, or truncates honestly.
  Placement rules, in order:

  1. checkbox — a ☐ glyph, a ``[ ]`` pair, or a drawn square rect whose
     option text matches the value;
  2. underscore blanks after the label's colon, bounded by the next colon
     (cell semantics), including wrapped rows resolved by clustering blanks
     into columns keyed to the most specific label token;
  3. drawn ruled lines: segmented values (pure dates/phones) align to the
     printed ``/`` glyphs; stroked lines with a clear band above (signature
     lines) take the value above them, clamped inside any enclosing box;
     otherwise beside the label on its baseline, or wrapped in the band
     below when it does not fit.

  Anything unplaceable is reported as a miss or a fail, never guessed at:
  **miss** means no such label on the form (with a did-you-mean), **fail**
  means the label exists but no blank takes the value. Every placement is
  recorded in a slot manifest (kind, rect) that the review step checks:
  rendered preview, overlap scan, tick-on-ink pixel check, and value-in-rect
  verification.

**Use it in two calls.** Call with no `fields` first to get the form map —
the exact key strings this PDF accepts (`survey.py`). Then call again with
values under those keys. No geometry probing is needed between the calls.
"""
from __future__ import annotations

import re
from pathlib import Path

from .geometry import (TICK as _TICK, clamp_to_box as _clamp_to_box,
                       norm as _norm, page_rect, page_text as _page_text,
                       rows as _rows, rules as _rules, boxes as _boxes,
                       size_range as _size_range, slots_of_word as _slots_of_word,
                       text_len as _text_len)
from . import survey

__all__ = ["fill_pdf"]

# a date or phone, with optional spaces around the delimiters: models and
# people both write '06 / 15 / 2027' when the form prints spaced blanks
_PURE_SEG = re.compile(r"\d{1,4}(?:\s*[/\-]\s*\d{1,4}){1,3}")

# fit_text defaults — the only geometry constants in the placement core.
FIT_MAX = 9.0
FIT_MIN = 7.0
FIT_BUFFER = 2.0   # points of breathing room inside any target rect
BOX_BUFFER = 3.0   # buffer from enclosing-box borders


# --------------------------------------------------------------------------- #
# the fit_text primitive: the one place text is ever written in flat mode
# --------------------------------------------------------------------------- #

def fit_text(page, rect, value, *, align="center", wrap=False,
             size=FIT_MAX, min_size=FIT_MIN, allow_truncate=True):
    """Fit `value` into `rect` and draw it. The single writer for flat mode.

    Single line first (shrinking size -> min_size); if `wrap`, word-wrap
    with shrinking until the wrapped block fits the rect height; else
    truncate with an ellipsis at min_size when partially possible.

    rect semantics: its bottom edge is the baseline for single lines; text
    is inset FIT_BUFFER from the left/right borders per `align`.
    Returns "ok" | "shrunk:<size>" | "wrapped:<n>" | "wrapped:<n> truncated"
    | "truncated" | None (nothing fit; nothing drawn).
    """
    value = str(value).strip()
    if not value or rect.width < 4 or rect.height < 4:
        return None

    def place(x, baseline, text, size):
        page.insert_text((x, baseline), text, fontsize=size, fontname="helv")

    def x_for(width_needed, align_=align):
        avail = rect.width - 2 * FIT_BUFFER
        if align_ == "left":
            return rect.x0 + FIT_BUFFER
        return rect.x0 + FIT_BUFFER + max(0.0, min((avail - width_needed) / 2, 6))

    # --- single line ------------------------------------------------------ #
    for s in _size_range(size, min_size):
        tw = _text_len(value, s)
        if tw <= rect.width - 2 * FIT_BUFFER:
            baseline = min(rect.y1 - 1.0, rect.y0 + s * 0.92)
            place(x_for(tw, s), baseline, value, s)
            return "ok" if s == size else f"shrunk:{s:g}"

    # --- wrapped block ------------------------------------------------------
    if wrap:
        for s in _size_range(size, min_size):
            lines, cur = [], ""
            for wd in value.split():
                trial = (cur + " " + wd).strip()
                if _text_len(trial, s) <= rect.width - 2 * FIT_BUFFER:
                    cur = trial
                else:
                    if cur:
                        lines.append(cur)
                    cur = wd
            if cur:
                lines.append(cur)
            # 1.45x keeps consecutive line bboxes clear of each other: the
            # Helvetica span box is ~1.38x the point size, so anything less
            # overlaps (1.25x -> 1pt, 1.35x -> 0.2pt, both review-flagged).
            step = s * 1.45
            if len(lines) * step <= rect.height:
                y = rect.y0 + s * 0.92
                truncated = False
                for ln in lines:
                    if y > rect.y1 - 1.0:
                        truncated = True
                        break
                    place(rect.x0 + FIT_BUFFER, y, ln, s)
                    y += step
                status = f"wrapped:{len(lines)}"
                if truncated:
                    status += " truncated"
                return status if s == size else f"{status} shrunk:{s:g}"

    # --- honest truncation --------------------------------------------------
    if not allow_truncate:
        return None  # nothing fit; caller may retry with a larger rect
    for s in (min_size,):
        clipped = value
        while clipped and _text_len(clipped + "…", s) > rect.width - 2 * FIT_BUFFER:
            clipped = clipped[:-1]
        if clipped:
            baseline = min(rect.y1 - 1.0, rect.y0 + s * 0.92)
            place(x_for(_text_len(clipped + "…", s), s), baseline, clipped + "…", s)
            return "truncated"
    return None


# --------------------------------------------------------------------------- #
# checkboxes
# --------------------------------------------------------------------------- #

def _tick_xy(page, center, marks):
    cx, cy = center
    page.draw_line((cx - 3.3, cy - 0.4), (cx - 1.0, cy + 2.6), color=(0, 0, 0), width=1.2)
    page.draw_line((cx - 1.0, cy + 2.6), (cx + 3.3, cy - 2.9), color=(0, 0, 0), width=1.2)
    marks.append((cx, cy))


def _target_word(value):
    """Map a value to the option word a checkbox label should carry."""
    v = str(value).strip().lower()
    if v in ("no", "false", "off", "0"):
        return "no"
    if v in ("yes", "true", "on", "1", "x"):
        return "yes"
    return _norm(v)


def _checkbox_on_row(row, target, scan=130.0):
    """First (cx, cy) of a ☐ glyph or [ ] pair on `row` whose option text
    matches `target`."""
    for i, w in enumerate(row):
        gsym = w[4].strip()
        if gsym not in (_TICK, "["):
            continue
        if gsym == "[":
            close = next((row[j] for j in range(i + 1, len(row))
                          if row[j][4].strip() == "]"), None)
            if close is None:
                continue
            cx, cy = (w[2] + close[0]) / 2, (w[1] + w[3]) / 2
            opt_start = close[2]
        else:
            cx, cy = (w[0] + w[2]) / 2, (w[1] + w[3]) / 2
            opt_start = w[2]
        opts = []
        for w2 in row[i + 1:]:
            t = w2[4].strip()
            if t == "]":
                continue
            if t in ("]", _TICK, "["):
                break
            if w2[0] >= opt_start and w2[0] < w[2] + scan:
                opts.append(w2[4])
        owords = [_norm(t) for t in re.split(r"[^A-Za-z0-9]+", " ".join(opts)) if t]
        if owords and (owords[0] == target or target in owords[:3]):
            return (cx, cy)
    return None


def _checkbox_squares(page, rows_, target):
    """Drawn-square checkbox convention: 6-24pt near-square rects with no
    glyph, matched by the option text to their right."""
    for dr in page.get_drawings():
        r = dr["rect"]
        if not (6 <= r.width <= 24 and 6 <= r.height <= 24
                and abs(r.width - r.height) <= 4):
            continue
        cx, cy = (r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2
        for row in rows_:
            if not any(abs(w[1] - cy) < 8 for w in row):
                continue
            opts = [w[4] for w in row if r.x1 - 2 <= w[0] < r.x1 + 130]
            owords = [_norm(t) for t in re.split(r"[^A-Za-z0-9]+", " ".join(opts)) if t]
            if owords and (owords[0] == target or target in owords[:3]):
                return (cx, cy)
    return None


# --------------------------------------------------------------------------- #
# strategies
# --------------------------------------------------------------------------- #

def _fill_acroform(doc, fields, out_path):
    """Fill a PDF that has real form fields. Exact placement, by name.

    PyMuPDF quirk: once one widget has been updated, updating a second one
    silently reverts the first (verified: both orders and both set/update
    orders fail when more than one field is touched). So each field is
    applied on its own save/reopen cycle. Slower, but the only order that
    verifiably sticks. Returns the reopened document for the caller to save.
    """
    import pymupdf

    results = []
    wanted = {_norm(k): (k, v) for k, v in fields.items()}
    temp_files = []
    names = _acroform_names(doc)

    for i, (name, (key, value)) in enumerate(wanted.items()):
        # A fresh temp file per iteration: PyMuPDF refuses to save a document
        # back to the file it was opened from, and after the first reopen the
        # current doc IS the previous temp.
        tmp = out_path.with_suffix(f".filling{i}.pdf")
        temp_files.append(tmp)
        doc.save(str(tmp))
        doc.close()
        doc = pymupdf.open(str(tmp))
        target = None
        for page in doc:
            for w in list(page.widgets()):
                if _norm(w.field_name or "") == name:
                    target = w
                    break
            if target is not None:
                break
        if target is None:
            results.append({"key": key, "status": "miss", "kind": "field",
                            "rect": None, "note": _did_you_mean(key, names)})
            continue
        try:
            if target.field_type_string.strip().lower() in ("checkbox", "btn", "button"):
                truthy = str(value).strip().lower() in ("1", "true", "yes", "on", "x")
                if truthy:
                    target.field_value = "Yes"
                    target.update()
                    if not target.field_value or target.field_value == "Off":
                        try:
                            target.field_value = target.on_state()
                            target.update()
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    target.field_value = "Off"
                    target.update()
            else:
                target.field_value = str(value)
                target.update()
            results.append({"key": key, "status": "ok", "kind": "field",
                            "rect": None, "note": f'field "{target.field_name}"'})
        except Exception:  # noqa: BLE001 - a bad field must not kill the fill
            results.append({"key": key, "status": "fail", "kind": "field",
                            "rect": None, "note": "widget rejected the value"})

    # `doc` now holds every applied change; caller saves it to out_path.
    for t in temp_files:
        t.unlink(missing_ok=True)
    return results, doc


def _acroform_names(doc) -> list[str]:
    out = []
    for page in doc:
        for w in page.widgets():
            if w.field_name:
                out.append(w.field_name)
    return out


def _acroform_map(doc, path: str) -> str:
    names = _acroform_names(doc)
    types = {}
    for page in doc:
        for w in page.widgets():
            types.setdefault(w.field_name, (w.field_type_string or "?").lower())
    lines = [f"form map: {path}, fillable PDF, {len(names)} fields",
             "pass these field names as `fields` keys"]
    for n in names:
        lines.append(f'  "{n}"'.ljust(34) + types.get(n, "?"))
    return "\n".join(lines)


def _did_you_mean(key, names, n=2) -> str:
    hit = survey.closest_keys(names, key, n)
    if not hit:
        return "no such label"
    return "no such label (closest: " + ", ".join(f'"{h}"' for h in hit) + ")"


def _match_slot(slots, key):
    """The form-map slot a field key names, or None.

    Exact normalized match first, then the slot whose key shares the most
    words with the field key (Jaccard, >= 0.6). None means the key is not in
    the map; the caller then falls back to label-row matching.
    """
    want = _norm(key)
    for s in slots:
        if _norm(s["key"]) == want:
            return s
    kt = set(t for t in re.split(r"[^a-z0-9]+", key.lower()) if t)
    if not kt:
        return None
    best, best_score = None, 0.0
    for s in slots:
        st = set(t for t in re.split(r"[^a-z0-9]+", s["key"].lower()) if t)
        if not st:
            continue
        score = len(kt & st) / len(kt | st)
        if score > best_score:
            best, best_score = s, score
    return best if best_score >= 0.6 else None


def _row_summary(row) -> str:
    text = " ".join(w[4] for w in row)
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= 46 else text[:43] + "..."


def _fill_flat(doc, fields):
    """Fill a flat PDF. Every text placement computes a target rect, then
    calls fit_text. Returns (results, marks); each result is
    {"key", "status": ok|trunc|miss|fail, "kind", "rect", "note"}."""
    results, marks = [], []
    wanted = {_norm(k): (k, v) for k, v in fields.items()}
    done: set[str] = set()
    # The form map is the contract: a field key must name one of its slots.
    # The slot also says which row to use, which is what makes a generic key
    # like "date" deterministic on a form that prints the word twice.
    form_slots = survey.form_slots(doc)

    def miss(key, note=None):
        if note is None:
            note = _did_you_mean(key, [s["key"] for s in form_slots])
        results.append({"key": key, "status": "miss", "kind": "-",
                        "rect": None, "note": note})
        done.add(key)

    def add(key, status, kind, rect, note=""):
        results.append({"key": key, "status": status, "kind": kind,
                        "rect": rect, "note": note})
        done.add(key)

    for page in doc:
        rows_ = _rows(page)
        rules_ = _rules(page)
        boxes_ = _boxes(page)
        slash_words = [w for w in page.get_text("words") if w[4].strip() == "/"]
        _spans, existing = _page_text(page)

        for name, (key, value) in wanted.items():
            if key in done:
                continue
            vnorm = _norm(str(value))
            kwords = [t for t in (_norm(x) for x in re.split(r"[^A-Za-z0-9]+", key)) if t]
            slot = _match_slot(form_slots, key)
            cand = [r for r in rows_
                    if kwords and all(t in _norm(" ".join(w[4] for w in r)) for t in kwords)]
            if slot is not None:
                sy0, sy1 = slot["rect"][1], slot["rect"][3]
                on_row = [r for r in cand if sy0 - 8 <= r[0][1] <= sy1 + 8]
                if on_row:
                    cand = on_row

            # --- 1. checkbox ------------------------------------------------
            # A key that names a tick slot ticks that slot directly: the map
            # already carries the center, so no option-word guessing.
            if slot is not None and slot["kind"] == "tick":
                if isinstance(value, bool) or vnorm in (
                        "true", "false", "yes", "no", "on", "off", "1", "0", "x"):
                    cx, cy = slot["rect"][0], slot["rect"][1]
                    if isinstance(value, bool) and value or vnorm in (
                            "true", "yes", "on", "1", "x"):
                        _tick_xy(page, (cx, cy), marks)
                        add(key, "ok", "checkbox", (cx, cy), "tick")
                    else:
                        add(key, "ok", "checkbox", (cx, cy), "left blank (value is no)")
                    continue
            target = _target_word(value)
            hit = None
            for r in cand:
                hit = _checkbox_on_row(r, target)
                if hit:
                    break
            if not hit:
                hit = _checkbox_squares(page, rows_, target)
            if hit:
                _tick_xy(page, hit, marks)
                add(key, "ok", "checkbox", (hit[0], hit[1]), "tick")
                continue

            # booleans / truthy words never become literal text
            if isinstance(value, bool) or vnorm in ("true", "false", "yes", "no", "on", "off"):
                if cand:
                    add(key, "fail", "-", None, "no checkbox on the label's row")
                else:
                    miss(key)
                continue

            def label_pos(r):
                """(x of first label word, x after the first colon on the row)."""
                tx = None
                for w in r:
                    wn = _norm(w[4])
                    if wn and (wn.startswith(kwords[0]) or kwords[0] in wn):
                        tx = w[0]
                        break
                if tx is None:
                    return None, None
                end = None
                for w in r:
                    if w[0] >= tx and w[4].rstrip().endswith(":"):
                        end = w[2]
                        break
                return tx, end

            sval = str(value).strip()
            # only a slash value is segmented; '555-010-2233' is one phone
            # number, not a date, and must not be split across printed blanks
            segs = ([p.strip() for p in re.split(r"/", sval)]
                    if "/" in sval and _PURE_SEG.fullmatch(sval) else None)

            # --- 2a. underscore blanks on the candidate row, cell-bounded ---
            slots = []
            for r in cand:
                tx, endw = label_pos(r)
                if tx is None or endw is None:
                    continue
                nextw = None
                for w in r:
                    if w[0] > endw and w[4].rstrip().endswith(":"):
                        nextw = w[0]
                        break
                hi = nextw if nextw is not None else 1e9
                slots = [sl for w in r for sl in _slots_of_word(w)
                         if endw - 2 <= sl[0] and sl[1] <= hi]
                if slots:
                    break

            # --- 2b. wrapped row below: cluster blanks into columns ---------
            if not slots:
                for r in cand:
                    idx = rows_.index(r)
                    if idx + 1 >= len(rows_):
                        continue
                    anchor = None
                    for kw in reversed(kwords):  # most specific token first
                        for w in r:
                            if kw in _norm(w[4]):
                                anchor = (w[0] + w[2]) / 2
                                break
                        if anchor is not None:
                            break
                    if anchor is None:
                        continue
                    all_slots = sorted(sl for w in rows_[idx + 1]
                                       for sl in _slots_of_word(w))
                    if not all_slots:
                        continue
                    # 12pt: blanks of one cell sit a few points apart
                    # ('(____) _____-________'), a neighbour cell is farther.
                    # A looser gap merged the phone cell with the email cell
                    # and the phone number landed in the email column.
                    clusters, cur = [], [all_slots[0]]
                    for sl in all_slots[1:]:
                        if sl[0] - cur[-1][1] > 12:
                            clusters.append(cur)
                            cur = [sl]
                        else:
                            cur.append(sl)
                    clusters.append(cur)
                    best = min(clusters,
                               key=lambda c: abs((c[0][0] + c[-1][1]) / 2 - anchor))
                    slots = best
                    break

            if slots:
                label = _row_summary(cand[0]) if cand else ""
                kind = _fill_slots(page, slots, sval, key, add, label)
                if kind is None:
                    add(key, "fail", "-", None, "blank too small for the value")
                continue

            # --- 3. drawn ruled lines ---------------------------------------
            lab = None
            for r in cand:
                tx, endw = label_pos(r)
                if tx is None:
                    continue
                if endw is None:  # no colon: default the blank to start after
                    endw = tx + 60  # the label run (validated by rule geometry)
                ly = r[0][1]
                near = [ru for ru in rules_
                        if ly - 5 <= ru[2] <= ly + 45
                        and ru[0] <= endw + 70 and ru[1] >= tx + 10]
                if near:
                    lab = (tx, endw, ly, near, r)
                    break
            if lab is None:
                if cand:
                    add(key, "fail", "-", None, "label found, no blank beside it")
                else:
                    miss(key)
                continue
            tx, endw, ly, near, lrow = lab
            label = _row_summary(lrow)
            bl = max(w[3] for w in lrow)

            # 3a. segmented values on the printed '/' row ---------------------
            # The slashes must sit in this label's own cell and just under the
            # label's baseline. A looser vertical window steals the next row's
            # slashes on tight forms (two dates printed on one cell row).
            if segs:
                def slashes_on(ru):
                    return sorted((w for w in slash_words
                                   if ru[0] - 5 <= w[0] <= ru[1] + 5
                                   and w[3] >= ru[2] - 14 and w[1] <= ru[2] + 2),
                                  key=lambda w: w[0])
                # the label's own cell rule (same row) is the wider field
                own_cell = next((ru for ru in near
                                 if abs(ru[2] - ly) < 8
                                 and ru[0] - 2 <= endw <= ru[1] + 2), None)
                if own_cell is None:  # blank sits after the label, not around it
                    after = sorted((ru for ru in near
                                    if abs(ru[2] - ly) < 8 and ru[0] >= endw - 2),
                                   key=lambda ru: ru[0])
                    own_cell = after[0] if after else None
                chosen = None
                if own_cell is not None:
                    sl = sorted((w for w in slash_words
                                 if own_cell[0] - 5 <= w[0] <= own_cell[1] + 5
                                 and bl - 2 <= w[1] <= bl + 42),
                                key=lambda w: w[0])
                    if len(sl) >= len(segs) - 1:
                        chosen = (own_cell, sl)
                label_above = chosen is None
                if chosen is None:
                    # a boxed date prints its label above the slash line, so
                    # no rule shares the label row: use the rule under the
                    # slashes (e.g. a sunscreen 'Expiration Date' box)
                    chosen = next(((ru, slashes_on(ru)) for ru in near
                                   if len(slashes_on(ru)) >= len(segs) - 1), None)
                if chosen:
                    ru, sl = chosen
                    # lift the baseline so digits clear the printed
                    # slash/rule bottoms instead of grazing them
                    baseline = max(w[3] for w in sl) - 3.5
                    # a label above the line does not bound the first blank:
                    # the rule's left edge does
                    start = (ru[0] + 2 if label_above or endw > ru[1] - 10
                             else max(ru[0] + 2, endw + 6))
                    xs = sorted({start, *[(w[0] + w[2]) / 2 for w in sl], ru[1] - 2})
                    rects = [page_rect(xs[i] + FIT_BUFFER, baseline - FIT_MAX,
                                       xs[i + 1] - 1, baseline)
                             for i in range(len(xs) - 1)]
                    rects = [rc for rc in rects if rc.width > 6]
                    if len(rects) >= len(segs):
                        # left-align each segment right after its delimiter
                        # (centering drifted years into wide spans)
                        for rc, v in zip(rects[:len(segs)], segs):
                            fit_text(page, rc, v, align="left", size=8, min_size=8)
                        add(key, "ok", "date-segments",
                            (rects[0].x0, rects[0].y0, rects[-1].x1, rects[-1].y1), label)
                        continue

            # 3b. stroked line with a clear band above: value goes above -----
            #     (clamped inside an enclosing box)
            own = None
            for ru in near:
                if abs(ru[2] - ly) < 12:
                    own = ru
                    break
            if own is None and near:
                own = near[0]
            row_rules = [ru for ru in rules_ if own and abs(ru[2] - own[2]) < 4]
            stroked = any(ru[4] == "s" for ru in ([own] if own else []) + row_rules)
            if stroked:
                band = page_rect(own[0] + 2, own[2] - FIT_MAX - 4,
                                 own[1] - 2, own[2] - 1.5)
                band = _clamp_to_box(band, boxes_, BOX_BUFFER)
                if band.height > 2 and not any(band.intersects(e) for e in existing):
                    status = fit_text(page, band, sval)
                    if status:
                        add(key, "ok", "above-line",
                            (band.x0, band.y0, band.x1, band.y1), label)
                        continue

            # 3c. beside the label, on the label's own baseline ---------------
            # First the label's own rule end (keeps values inside their cell,
            # e.g. a name must not run into the next cell's label), then the
            # full row union for values that legitimately span both halves.
            x_right_own = own[1] - FIT_BUFFER if own else endw + 300
            x_right_union = max(ru[1] for ru in (row_rules or [own])) - FIT_BUFFER \
                if (row_rules or own) else x_right_own
            sval_w = _text_len(sval, FIT_MAX)
            x0_ = max((own[0] + 2) if own else endw + 6, endw + 6)
            for xr in (x_right_own, x_right_union):
                if xr - x0_ < 20 or sval_w > xr - x0_ - 2 * FIT_BUFFER:
                    continue
                rect = page_rect(x0_, bl - FIT_MAX - 1, xr, bl)
                if any(rect.intersects(e) for e in existing):
                    continue
                status = fit_text(page, rect, sval)
                if status and not status.startswith("truncated"):
                    add(key, "ok", "beside-label",
                        (rect.x0, rect.y0, rect.x1, rect.y1), label)
                    break
            if key in done:
                continue

            # 3d. band below the label: wrap inside it ------------------------
            below = sorted((ru for ru in rules_ if ru[2] > bl + 2), key=lambda ru: ru[2])
            next_ru = below[0] if below else None
            band_bottom = (next_ru[2] - FIT_BUFFER) if next_ru else bl + 30
            x_left = max(own[0] + FIT_BUFFER, tx - 2) if own else tx
            x_right_band = (next_ru[1] - FIT_BUFFER) if next_ru else x_left + 300
            rect = _clamp_to_box(
                page_rect(x_left, bl + 2, x_right_band, band_bottom), boxes_, BOX_BUFFER)
            if rect.width < 40 or rect.height < 6:
                add(key, "fail", "-", None, "no room below the label")
                continue
            # Probe without drawing; forms often draw the fill band smaller
            # than the text it holds, so allow one line of spill past the
            # next rule before truncating (user-accepted on WIS forms).
            status = fit_text(page, rect, sval, wrap=True, allow_truncate=False)
            if status is None:
                spill = page_rect(rect.x0, rect.y0, rect.x1,
                                  rect.y1 + FIT_MAX * 1.35)
                status = fit_text(page, spill, sval, wrap=True)
                if status is not None:
                    rect = spill
            if status:
                code = "trunc" if "truncated" in status else "ok"
                add(key, code, "band-below",
                    (rect.x0, rect.y0, rect.x1, rect.y1), label)
            else:
                add(key, "fail", "-", None, "value too long for the space")

    for name, (key, _v) in wanted.items():
        if key not in done:
            add(key, "fail", "-", None, "not reached")
    return results, marks


def _fill_slots(page, slots, sval, key, add, label) -> str | None:
    """Place a value into underscore slot rects (strategy 2).

    One slot per value part when the parts and the slots have the same count
    ('555-010-2233' into '(____) _____-________'), else the widest single
    slot, else the union of the slots. Returns the kind, or None.
    """
    def slot_rect(sl):
        return page_rect(sl[0], sl[2], sl[1], sl[3])

    small = [sl for sl in slots if (sl[1] - sl[0]) < 60]
    parts = [p for p in re.split(r"[/\-]", sval) if p.strip()]
    if len(parts) >= 2 and len(parts) == len(small):
        for sl, v in zip(small, parts):
            fit_text(page, slot_rect(sl), v.strip(), align="center", size=8, min_size=8)
        add(key, "ok", "parts",
            (small[0][0], small[0][2], small[-1][1], small[-1][3]), label)
        return "parts"

    sl = max(slots, key=lambda x: x[1] - x[0])
    if len(parts) >= 2 and len(slots) > 1:
        # a segmented value that does not match the parts one-for-one still
        # belongs across the whole cell, not in one box of it
        union = page_rect(min(s[0] for s in slots), min(s[2] for s in slots),
                          max(s[1] for s in slots), max(s[3] for s in slots))
        status = fit_text(page, union, sval)
        if status:
            add(key, "trunc" if status.startswith("truncated") else "ok", "blank",
                (union.x0, union.y0, union.x1, union.y1), label)
            return "blank"
    status = fit_text(page, slot_rect(sl), sval)
    if status and not status.startswith("truncated"):
        add(key, "ok", "blank", (sl[0], sl[2], sl[1], sl[3]), label)
        return "blank"
    if len(slots) > 1:  # the value needs the whole cell, not one blank in it
        union = page_rect(min(s[0] for s in slots), min(s[2] for s in slots),
                          max(s[1] for s in slots), max(s[3] for s in slots))
        status = fit_text(page, union, sval)
        if status:
            add(key, "trunc" if status.startswith("truncated") else "ok", "blank",
                (union.x0, union.y0, union.x1, union.y1), label)
            return "blank"
    if status:
        add(key, "trunc", "blank", (sl[0], sl[2], sl[1], sl[3]), label)
        return "blank"
    return None


# --------------------------------------------------------------------------- #
# self-review: render + verify
# --------------------------------------------------------------------------- #

def _review(doc, out_path, marks, manifest):
    """Render a preview PNG and run geometry + pixel + manifest checks.

    Returns report lines; never raises on a cosmetic failure.
    """
    import pymupdf

    lines = []
    preview = out_path.with_suffix(".preview.png")
    doc[0].get_pixmap(dpi=110).save(str(preview))
    lines.append(f"preview: {preview.name}")

    page = doc[0]
    # 1) overlap scan between real (non-placeholder) text
    spans = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                spans.append((pymupdf.Rect(s["bbox"]), s["text"].strip()))

    def placeholder(t):
        return (not t) or "_" in t or _TICK in t or t in {"/", "-", ".", "(", ")", ":"}

    overlaps = 0
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            a, b_ = spans[i], spans[j]
            if placeholder(a[1]) or placeholder(b_[1]):
                continue
            r = a[0] & b_[0]
            if not r.is_empty and r.get_area() > 4:
                overlaps += 1
    lines.append(f"overlaps: {overlaps} {'(clean)' if not overlaps else 'REVIEW NEEDED'}")

    # 2) pixel check: every tick center must sit on dark ink
    if marks:
        pix = page.get_pixmap(dpi=150)
        scale = 150 / 72
        bad = 0
        for cx, cy in marks:
            px, py = int(cx * scale), int(cy * scale)
            dark = 0
            for dx in range(-6, 7):
                for dy in range(-6, 7):
                    x, y = px + dx, py + dy
                    if 0 <= x < pix.width and 0 <= y < pix.height:
                        if pix.pixel(x, y)[0] < 128:
                            dark += 1
            if dark < 8:
                bad += 1
        lines.append(f"ticks: {len(marks) - bad}/{len(marks)} landed on ink"
                     + ("" if not bad else f" ({bad} off)"))

    # 3) slot manifest: value text must appear inside its target rect
    words = page.get_text("words")
    off = 0
    for entry in manifest:
        if entry["kind"] == "checkbox":
            continue
        x0, y0, x1, y1 = entry["rect"]
        r = pymupdf.Rect(x0 - 4, y0 - 6, x1 + 4, y1 + 6)
        found = False
        for w in words:
            wc = ((w[0] + w[2]) / 2, (w[1] + w[3]) / 2)
            if r.contains(pymupdf.Point(*wc)) and w[4].strip():
                found = True
                break
        if not found:
            off += 1
            lines.append(f"  manifest: '{entry['key']}' not found in its rect")
    if manifest:
        lines.append(f"manifest: {len(manifest) - off}/{len(manifest)} values verified in rect"
                     + ("" if not off else " REVIEW NEEDED"))
    return lines


# --------------------------------------------------------------------------- #
# report
# --------------------------------------------------------------------------- #

_STATUS_LABEL = {"ok": "ok", "trunc": "trunc", "miss": "miss", "fail": "fail"}


def _report(mode, out_path, results, review_lines):
    placed = [r for r in results if r["status"] in ("ok", "trunc")]
    missed = [r for r in results if r["status"] == "miss"]
    failed = [r for r in results if r["status"] == "fail"]

    lines = [f"mode: {mode}", f"wrote: {out_path}",
             f"placed {len(placed)}/{len(results)}"]
    width = max([len(r["key"]) for r in results] + [8])
    for r in placed:
        detail = r["kind"]
        if r["rect"] and len(r["rect"]) == 4:
            x0, y0, x1, y1 = r["rect"]
            detail += f" ({x0:.0f},{y0:.0f},{x1:.0f},{y1:.0f})"
        elif r["rect"]:
            detail += f" ({r['rect'][0]:.0f},{r['rect'][1]:.0f})"
        if r["note"] and r["kind"] != "checkbox":
            detail += f'  on "{r["note"]}"'
        lines.append(f'  {_STATUS_LABEL[r["status"]]:<5} "{r["key"]}"'.ljust(
            12 + width) + detail)
    for r in missed:
        lines.append(f'  miss  "{r["key"]}"'.ljust(12 + width) + r["note"])
    for r in failed:
        lines.append(f'  fail  "{r["key"]}"'.ljust(12 + width) + r["note"])
    if missed:
        lines.append("miss = no such label on this form; call again with no "
                     "`fields` to get the form map")
    lines.extend(review_lines)

    # a review line that says REVIEW NEEDED is a problem the user must see:
    # a clean verdict with an overlap in the page is a lie
    review_problems = sum(1 for line in review_lines if "REVIEW NEEDED" in line)
    issues = len(missed) + len(failed) + review_problems
    verdict = "clean" if not issues else f"{issues} need attention"
    lines.append(f"VERDICT: {verdict}")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def fill_pdf(pdf_path: Path, fields: dict | None, out_path: Path | None = None) -> str:
    """Fill `pdf_path` with `fields` and save the result. Returns a report.

    With no `fields`, returns the form map instead: the exact key strings to
    pass on the next call (AcroForm field names, or the flat form's labels).
    """
    import pymupdf

    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        raise FileNotFoundError(str(pdf_path))
    out_path = Path(out_path) if out_path else pdf_path.with_name(pdf_path.stem + "-filled.pdf")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open(str(pdf_path))
    has_fields = bool(list(doc[0].widgets()))

    if not fields:
        try:
            title = survey.form_map(doc, pdf_path.name) if not has_fields \
                else _acroform_map(doc, pdf_path.name)
        finally:
            doc.close()
        return title

    if has_fields:
        results, doc = _fill_acroform(doc, fields, out_path)
        marks, mode = [], "acroform"
    else:
        results, marks = _fill_flat(doc, fields)
        mode = "flat"

    doc.save(str(out_path))
    doc.close()

    review_lines = []
    try:
        check = pymupdf.open(str(out_path))
        manifest = [r for r in results if r["rect"]]
        review_lines = _review(check, out_path, marks, manifest)
        check.close()
    except Exception as exc:  # noqa: BLE001 - review must not break the fill
        review_lines = [f"review failed: {type(exc).__name__}: {exc}"]
    return _report(mode, out_path, results, review_lines)
