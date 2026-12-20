"""Read a document file as text, for the `read_document` tool.

Reuses the format table and the poppler/LibreOffice pipeline in `paged.py`.
PDF, Word, Excel and PowerPoint become page text; markdown and plain text are
returned as-is. Pages with no usable text layer (scans) say so instead of
returning junk. Images are refused: a text tool cannot describe them.
"""

from __future__ import annotations

from pathlib import Path

from .limits import MAX_DOC_BYTES
from .paged import is_text, page_count, page_text, to_pdf
from .protocol import AttachmentError, Format
from .registry import find

NO_TEXT = ("(this page has no usable text layer; it is probably a scanned "
           "image; OCR or vision is needed)")
SUPPORTED = "PDF, Word, Excel, PowerPoint, TCX, markdown and text files"


def read_document(path: Path | str, *, start_page: int | None = None,
                  end_page: int | None = None, max_chars: int = 10000,
                  max_pages: int = 20) -> str:
    """Text of one workspace file, capped by characters and page count."""
    target = Path(path)
    try:
        size = target.stat().st_size
    except OSError:
        raise AttachmentError(f"no such file: {target.name}") from None
    if size > MAX_DOC_BYTES:
        raise AttachmentError(
            f"{target.name} is larger than {MAX_DOC_BYTES // (1024 * 1024)} MB")
    try:
        data = target.read_bytes()
    except OSError as exc:
        raise AttachmentError(f"cannot read {target.name}: {exc}") from None
    fmt = find(data)
    if fmt is None:
        raise AttachmentError(
            f"unsupported file type for {target.name}; read_document reads "
            f"{SUPPORTED}")
    if fmt.category == "image":
        raise AttachmentError(
            f"{target.name} is an image; read_document does not read images "
            "(OCR or vision is needed)")
    budget = max(1, int(max_chars))
    if fmt.kind in ("md", "txt", "tcx"):
        return _text_file(target.name, fmt, data, budget)
    return _paged_file(target, fmt, start_page, end_page, budget,
                       max(1, int(max_pages)))


def _text_file(name: str, fmt: Format, data: bytes, budget: int) -> str:
    text = data.decode("utf-8", "replace").strip()
    label = "text" if fmt.kind == "txt" else fmt.label
    head = f"File: {name} ({label}, {len(text)} chars)\n"
    body = text or "(empty file)"
    if len(head) + len(body) <= budget:
        return head + body
    note = "\n[... cut at the output limit ...]"
    room = max(0, budget - len(head) - len(note))
    if room == 0:
        return (head + body)[:budget]
    return head + body[:room].rstrip() + note


def _paged_file(path: Path, fmt: Format, start_page: int | None,
                end_page: int | None, budget: int, max_pages: int) -> str:
    pdf = path if fmt.kind == "pdf" else to_pdf(path)
    count = page_count(pdf)
    start = 1 if start_page is None else int(start_page)
    end = count if end_page is None else int(end_page)
    if start < 1 or start > count:
        raise AttachmentError(f"start_page must be between 1 and {count}")
    if end < start:
        raise AttachmentError("end_page must be at least start_page")
    end = min(end, count)
    page_limit_hit = end - start + 1 > max_pages
    if page_limit_hit:
        end = start + max_pages - 1

    pages = f"{count} page" + ("" if count == 1 else "s")
    header = f"File: {path.name} ({fmt.label}, {pages})\n"
    if start != 1 or end != count:
        header += f"Pages {start}-{end} of {count}.\n"
        if page_limit_hit:
            header += (f"(page limit {max_pages}; ask for another page "
                       f"range to read more.)\n")
    cut_note = f"\n[... cut at {budget} chars; ask for a smaller page range ...]"
    if len(header) + len(cut_note) >= budget:
        return header.rstrip("\n")[:budget]

    parts = [header.rstrip("\n")]
    used = len(header)
    cut = False
    for number in range(start, end + 1):
        body = page_text(pdf, number)
        text = body.strip() if is_text(body) else NO_TEXT
        block_head = f"--- page {number} of {count} ---\n"
        block = block_head + text + "\n"
        if used + len(block) <= budget - len(cut_note):
            parts.append(block.rstrip("\n"))
            used += len(block)
            continue
        room = budget - len(cut_note) - used
        if room > len(block_head) + 20:
            parts.append(block_head + text[: room - len(block_head)].rstrip())
        elif room > len(block_head):
            parts.append(block_head.rstrip("\n"))
        cut = True
        break
    result = "\n".join(part for part in parts if part)
    if cut:
        result += cut_note
    return result[:budget]


__all__ = ["NO_TEXT", "read_document"]
