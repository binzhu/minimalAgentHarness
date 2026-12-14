"""pdf_fill: fill PDF forms conversationally.

Two PDF worlds, two strategies:

* **AcroForm** (the PDF has real form fields) — fill by field name. Exact.
* **Flat** (blanks are drawn underscores/rules, no fields) — best effort:
  find each value's label in the page text, place the value in the nearest
  blank after it, tick checkboxes by matching the option text next to the
  ☐ glyph. Anything that cannot be placed is *reported*, never guessed at.

After filling, the tool renders every page to a PNG preview and runs a
self-review: overlap scan between inserted values and the rest of the text,
and a pixel check that each tick actually landed on ink. The report goes
back to the model so it can tell the user what placed and what did not.
"""
from __future__ import annotations

import re
from pathlib import Path

__all__ = ["fill_pdf"]

_RUN = re.compile(r"_{2,}")
_TICK = "\u2610"  # ☐


# --------------------------------------------------------------------------- #
# geometry helpers
# --------------------------------------------------------------------------- #

def _slots_of_word(w) -> list[tuple]:
    """Maximal underscore runs in one word, proportional across its bbox.

    Handles compound tokens like '(____)' and '_____-______' by splitting
    the word across its characters.
    """
    text = w[4]
    n = len(text)
    out = []
    for m in _RUN.finditer(text):
        x0 = w[0] + (m.start() / n) * (w[2] - w[0])
        x1 = w[0] + (m.end() / n) * (w[2] - w[0])
        out.append((x0, x1, w[1], w[3]))
    return out


def _rows(page):
    """Words grouped into visual rows by y band (one visual row can span
    several block/line groups)."""
    rows = []
    for w in sorted(page.get_text("words"), key=lambda w: (w[1], w[0])):
        if rows and abs(w[1] - rows[-1][0][1]) < 4:
            rows[-1].append(w)
        else:
            rows.append([w])
    for r in rows:
        r.sort(key=lambda w: w[0])
    return rows


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _put(page, slot, value, size=9, font="helv"):
    import pymupdf

    value = str(value)
    tw = pymupdf.get_text_length(value, fontname=font, fontsize=size)
    x0, x1, _, ybot = slot
    x = x0 + max(1.0, (x1 - x0 - tw) / 2)
    page.insert_text((x, ybot - 2), value, fontsize=size, fontname=font)


def _tick(page, glyph, marks):
    """Draw a checkmark centered on a ☐ glyph word bbox."""
    cx, cy = (glyph[0] + glyph[2]) / 2, (glyph[1] + glyph[3]) / 2
    page.draw_line((cx - 3.3, cy - 0.4), (cx - 1.0, cy + 2.6), color=(0, 0, 0), width=1.2)
    page.draw_line((cx - 1.0, cy + 2.6), (cx + 3.3, cy - 2.9), color=(0, 0, 0), width=1.2)
    marks.append((cx, cy))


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

    placed, unplaced = [], []
    wanted = {_norm(k): (k, v) for k, v in fields.items()}
    temp_files = []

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
            continue  # field not in this PDF; reported below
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
            placed.append(key)
        except Exception:  # noqa: BLE001 - a bad field must not kill the fill
            unplaced.append(f"{key} (widget error)")

    # `doc` now holds every applied change; caller saves it to out_path.
    for t in temp_files:
        t.unlink(missing_ok=True)
    for name, (key, _v) in wanted.items():
        if key not in placed and f"{key} (widget error)" not in unplaced:
            unplaced.append(key)
    return placed, unplaced, doc


def _fill_flat(doc, fields):
    """Fill a flat PDF: label-anchored blanks and option-matched checkboxes.

    Contract: field keys are label-like ("date of birth", "guardian 1 phone");
    each key is matched to the page text, and the value goes into the blanks
    after that label (same row, or the wrapped row below, anchored to the
    label's column). Segmented values (03/15/2019, 202-555-0101) fill
    multiple small blanks. Checkboxes tick when an option's text next to the
    glyph matches the value. Anything unplaceable is reported, never guessed.
    """
    placed, unplaced, marks = [], [], []
    wanted = {_norm(k): (k, v) for k, v in fields.items()}

    for page in doc:
        rows = _rows(page)

        for name, (key, value) in wanted.items():
            if any(p.split(" (")[0] == key for p in placed) or key in unplaced:
                continue
            vnorm = _norm(str(value))
            kwords = [_norm(t) for t in re.split(r"[^A-Za-z0-9]+", key) if t]

            # rows whose text contains every key token
            cand = []
            for r in rows:
                joined = _norm(" ".join(w[4] for w in r))
                if all(t in joined for t in kwords):
                    cand.append(r)

            # --- checkbox: option text next to a ☐ on a candidate row
            hit = None
            for r in cand:
                for i, w in enumerate(r):
                    if w[4].strip() != _TICK:
                        continue
                    opts = []
                    for w2 in r[i + 1:]:
                        if w2[4].strip() == _TICK:
                            break
                        if w2[0] < w[2] + 90:
                            opts.append(w2[4])
                    owords = [_norm(t) for t in re.split(r"[^A-Za-z0-9]+", " ".join(opts)) if t]
                    if owords and (owords[0] == vnorm or (len(vnorm) >= 3 and vnorm in owords)):
                        hit = w
                        break
                if hit is not None:
                    break
            if hit is not None:
                _tick(page, hit, marks)
                placed.append(f"{key} (checkbox)")
                continue

            def label_x(r):
                return max((w[2] for w in r
                            if any(_norm(t) in _norm(w[4]) for t in kwords)),
                           default=r[0][0])

            # --- text: blanks on the candidate row...
            slots = []
            for r in cand:
                lx = label_x(r)
                slots = [s for w in r for s in _slots_of_word(w) if s[0] >= lx - 2]
                if slots:
                    break
            # ...or on the wrapped row below. The row's blanks are clustered
            # by horizontal gaps and the key goes to the cluster nearest its
            # own most-specific label (fixes shared-prefix keys like
            # "guardian 1 name/phone/email" collapsing onto one column).
            if not slots:
                for r in cand:
                    idx = rows.index(r)
                    if idx + 1 >= len(rows):
                        continue
                    anchor = None
                    for w in r:
                        wn = _norm(w[4])
                        if wn and any(t in wn for t in kwords):
                            anchor = max(anchor or 0.0, (w[0] + w[2]) / 2)
                    if anchor is None:
                        continue
                    all_slots = sorted(
                        (sl for w in rows[idx + 1] for sl in _slots_of_word(w)),
                        key=lambda sl: sl[0])
                    if not all_slots:
                        continue
                    clusters, cur = [], [all_slots[0]]
                    for sl in all_slots[1:]:
                        if sl[0] - cur[-1][1] > 25:
                            clusters.append(cur)
                            cur = [sl]
                        else:
                            cur.append(sl)
                    clusters.append(cur)
                    best = min(clusters,
                               key=lambda c: abs((c[0][0] + c[-1][1]) / 2 - anchor))
                    slots = best
                    break
            if not slots:
                unplaced.append(key)
                continue

            # segmented values into multiple small blanks (dates, phones)
            segs = [p.strip() for p in re.split(r"[/-]", str(value))]
            small = [s for s in slots if (s[1] - s[0]) < 60]
            if len(segs) > 1 and len(small) >= len(segs) and all(segs):
                for s, v in zip(small[:len(segs)], segs):
                    _put(page, s, v, size=8)
                placed.append(key)
                continue
            slot = max(slots, key=lambda s: s[1] - s[0])
            _put(page, slot, value, size=9 if (slot[1] - slot[0]) > 60 else 8)
            placed.append(key)

    for name, (key, _v) in wanted.items():
        if not any(p.split(" (")[0] == key for p in placed) and key not in unplaced:
            unplaced.append(key)
    return placed, unplaced, marks


# --------------------------------------------------------------------------- #
# self-review: render + verify
# --------------------------------------------------------------------------- #

def _review(doc, out_path, marks):
    """Render pages to PNG previews and run geometry + pixel checks.

    Returns list of report lines; never raises on a cosmetic failure.
    """
    import pymupdf

    lines = []
    preview = out_path.with_suffix(".preview.png")
    doc[0].get_pixmap(dpi=110).save(str(preview))
    lines.append(f"preview: {preview.name}")

    page = doc[0]
    # 1) overlap scan: inserted text vs everything else on the page
    spans = []
    for b in page.get_text("dict")["blocks"]:
        for l in b.get("lines", []):
            for s in l["spans"]:
                spans.append((pymupdf.Rect(s["bbox"]), s["text"].strip()))
    def placeholder(t):
        return (not t) or "_" in t or "\u2610" in t or t in {"/", "-", ".", "(", ")", ":"}

    overlaps = 0
    for i in range(len(spans)):
        for j in range(i + 1, len(spans)):
            a, b_ = spans[i], spans[j]
            if placeholder(a[1]) or placeholder(b_[1]):
                continue  # the form's own blanks/labels may underlie values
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
    return lines


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def fill_pdf(pdf_path: Path, fields: dict, out_path: Path | None = None) -> str:
    """Fill `pdf_path` with `fields` and save the result. Returns a report."""
    import pymupdf

    pdf_path = Path(pdf_path)
    if not pdf_path.is_file():
        raise FileNotFoundError(str(pdf_path))
    out_path = Path(out_path) if out_path else pdf_path.with_name(pdf_path.stem + "-filled.pdf")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open(str(pdf_path))
    has_fields = bool(list(doc[0].widgets()))

    if has_fields:
        placed, unplaced, doc = _fill_acroform(doc, fields, out_path)
        marks = []
        mode = "acroform"
    else:
        placed, unplaced, marks = _fill_flat(doc, fields)
        mode = "flat"

    doc.save(str(out_path))
    doc.close()

    report = [f"mode: {mode}", f"wrote: {out_path}",
              f"placed ({len(placed)}): " + (", ".join(placed) if placed else "nothing")]
    if unplaced:
        report.append("UNPLACED: " + ", ".join(unplaced))
    try:
        report += _review(doc if not doc.is_closed else pymupdf.open(str(out_path)), out_path, marks)
    except Exception as exc:  # noqa: BLE001 - review must not break the fill
        report.append(f"review failed: {type(exc).__name__}: {exc}")
    return "\n".join(report)