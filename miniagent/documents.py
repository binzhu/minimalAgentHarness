"""Documents attached to a turn: text where there is text, pixels where there is not.

A model that reads images cannot read a PDF, and a PDF is not always text: the
same `.pdf` may be a spreadsheet export with a perfect text layer, a scan of a
signed contract with none at all, or — common enough to matter — twenty text
pages and one scanned appendix. So the decision is not "this file or that
file", it is made per page, from the file itself:

* `pdftotext` on a single page, `-f N -l N`, gives that page's text.
* If it holds enough characters to be a page of content, the page is text.
* If it holds a handful of stray characters — a scan whose only "text" is a
  printer's stamp — or a wall of `(cid:1234)` glyph ids from an unmapped font,
  it has no usable text layer and is rendered to a PNG with `pdftoppm`.

Nothing here needs a Python PDF library: poppler's command-line tools are
already a hard requirement of any box that previews PDFs, and they do the job
better than a pure-Python parser would. Word, Excel and PowerPoint files take
the same road — LibreOffice renders them to PDF once, then the per-page loop
does not care where the pages came from.

The cap is `MAX_PAGES`. It is not about disk or memory: every page costs the
model tokens, a scanned page about a thousand of them, and a 200-page report
attached by accident is a bill nobody asked for.
"""

from __future__ import annotations

import io
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

# --------------------------------------------------------------------------- #
# Limits and knobs
# --------------------------------------------------------------------------- #

# Pages past this are refused rather than truncated: half a document silently
# answered is worse than being told the document is too long.
MAX_PAGES = 20

# A page is worth reading as text only if it has this much non-space content,
# of which this much has to be actual letters and digits. Email wording is not
# the test — invoices, statements and data sheets are mostly numbers and
# punctuation, and they are exactly the pages people attach. What the two
# floors rule out is the other case: a scan with nothing on it but a footer
# ("Page 3 of 40"), or a page of nothing but rules and bullets.
MIN_PAGE_CHARS = 24
MIN_ALNUM = 12

# PDF points are 1/72 inch; 120 dpi is about what a phone screenshot gives and
# is enough for OCR-free reading of body text, at roughly a quarter the tokens
# of a 300 dpi render.
SCAN_DPI = 120

TEXT_TIMEOUT = 60
RASTER_TIMEOUT = 120
CONVERT_TIMEOUT = 180  # LibreOffice's first start unpacks its profile

PDF_MIME = "application/pdf"
_DOC = "application/msword"  # legacy Word 97-2003
_XLS = "application/vnd.ms-excel"  # legacy Excel 97-2003
_PPT = "application/vnd.ms-powerpoint"  # legacy PowerPoint 97-2003
_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

# What the browser may send and the upload route may store.
DOCUMENT_TYPES = {
    PDF_MIME: "pdf",
    _DOC: "doc",
    _XLS: "xls",
    _PPT: "ppt",
    _DOCX: "docx",
    _XLSX: "xlsx",
    _PPTX: "pptx",
}
MIME_FOR_KIND = {kind: mime for mime, kind in DOCUMENT_TYPES.items()}


class DocumentError(ValueError):
    """The bytes cannot be read as a document this server will attach."""


@dataclass
class Page:
    """One page and the way it should reach the model."""

    number: int
    mode: str  # "text" | "image" — "image" means "no usable text layer"
    chars: int


@dataclass
class Document:
    """A stored document, classified once when it was uploaded."""

    name: str
    kind: str  # "pdf" | "doc" | "docx" | "xls" | "xlsx" | "ppt" | "pptx"
    pdf: Path  # the PDF that pdftotext and pdftoppm read
    pages: list[Page] = field(default_factory=list)
    text: list[str] = field(default_factory=list)  # per page; "" when unusable

    @property
    def count(self) -> int:
        return len(self.pages)

    @property
    def mode(self) -> str:
        """The whole-document verdict, so the page can label the attachment."""
        modes = {page.mode for page in self.pages}
        if modes == {"text"}:
            return "text"
        if modes == {"image"}:
            return "image"
        return "mixed"

    @property
    def raster_pages(self) -> list[int]:
        return [page.number for page in self.pages if page.mode != "text"]

    @property
    def text_chars(self) -> int:
        return sum(len(body) for body in self.text)

    def summary(self) -> str:
        """One line the page shows on the attachment chip."""
        pages = f"{self.count} page" + ("" if self.count == 1 else "s")
        if self.mode == "text":
            return f"{pages} · text"
        if self.mode == "image":
            return f"{pages} · no text layer, sent as images"
        return (f"{pages} · {len(self.raster_pages)} without a text layer, "
                f"sent as images")


# --------------------------------------------------------------------------- #
# Sniffing
# --------------------------------------------------------------------------- #


def sniff(data: bytes) -> str | None:
    """The document kind behind these bytes, or `None` if they are not one.

    The label the client attached is not consulted: browsers disagree about
    `.docx` (some say `application/octet-stream`) and a mislabelled file that
    reaches a parser by its extension is how you get one format parsed as
    another.
    """
    if data.startswith(b"%PDF-"):
        return "pdf"
    if data.startswith(b"PK\x03\x04"):
        return _ooxml_kind(data)
    if data.startswith(_OLE2_MAGIC):
        return _ole_kind(data)
    return None


# A pre-OOXML Office file is an OLE2 compound document; its streams are named
# in the file's directory, stored as UTF-16 little endian. The main stream names
# the application, which is enough to tell Word from Excel from PowerPoint.
_OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OLE2_KINDS = (
    ("WordDocument", "doc"),
    ("PowerPoint Document", "ppt"),
    ("Workbook", "xls"),  # Excel 97-2003
    ("Book", "xls"),  # Excel 5/95
)


def _ole_kind(data: bytes) -> str | None:
    """Which legacy Office format this OLE2 container holds, if any."""
    for stream, kind in _OLE2_KINDS:
        if _has_stream(data, stream):
            return kind
    return None


def _has_stream(data: bytes, name: str) -> bool:
    """Is this stream's name one of the container's directory entries?

    A directory name is a null-terminated UTF-16LE string in a fixed 64-byte
    field, so the terminator is what keeps `Book` from matching the `Bookmark`
    text inside a Word document's own bytes.
    """
    return name.encode("utf-16-le") + b"\x00\x00" in data


def _ooxml_kind(data: bytes) -> str | None:
    """An OOXML file is a zip whose entries name the application that wrote it."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, OSError):
        return None
    if "word/document.xml" in names:
        return "docx"
    if "xl/workbook.xml" in names:
        return "xlsx"
    if "ppt/presentation.xml" in names:
        return "pptx"
    return None


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def classify(path: Path, name: str, kind: str) -> Document:
    """Read every page once and decide, page by page, text or pixels.

    The text is kept, not re-extracted later: the classification pass already
    has it, and the harness asks for the same pages again on every step of the
    turn (the whole transcript is resent each time).
    """
    pdf = path if kind == "pdf" else to_pdf(path)
    count = page_count(pdf)
    if count == 0:
        raise DocumentError("document has no pages")
    if count > MAX_PAGES:
        raise DocumentError(
            f"document has {count} pages; attach up to {MAX_PAGES}"
        )
    pages: list[Page] = []
    texts: list[str] = []
    for number in range(1, count + 1):
        body = page_text(pdf, number)
        usable = is_text(body)
        pages.append(Page(number, "text" if usable else "image", len(body)))
        texts.append(body if usable else "")
    return Document(name=name, kind=kind, pdf=pdf, pages=pages, text=texts)


def page_count(pdf: Path) -> int:
    """How many pages, straight from `pdfinfo`'s header block."""
    code, out, err = _run(["pdfinfo", str(pdf)], TEXT_TIMEOUT, "pdfinfo")
    if code != 0:
        raise DocumentError(_reason("cannot read this PDF", err))
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                break
    raise DocumentError("cannot read this PDF: it reports no page count")


def page_text(pdf: Path, number: int) -> str:
    """One page's text layer, laid out the way it looks on the page."""
    code, out, err = _run(
        ["pdftotext", "-layout", "-enc", "UTF-8",
         "-f", str(number), "-l", str(number), str(pdf), "-"],
        TEXT_TIMEOUT, "pdftotext",
    )
    if code != 0:
        raise DocumentError(_reason(f"cannot read page {number}", err))
    return out.decode("utf-8", "replace")


def is_text(body: str) -> bool:
    """Is this page's text worth sending, or is it a scan in disguise?

    Three ways a text layer lies: it is empty, it is a handful of characters
    (a stamp, a printer's mark), or it is `(cid:1234)` for every glyph because
    the font had no Unicode mapping. The last one *looks* long, so length alone
    is not enough — hence the count of characters that are actually letters or
    digits.
    """
    compact = "".join(body.split())
    if len(compact) < MIN_PAGE_CHARS:
        return False
    if body.count("(cid:") >= 3:
        return False
    return sum(character.isalnum() for character in compact) >= MIN_ALNUM


def raster(pdf: Path, number: int, dpi: int = SCAN_DPI) -> bytes:
    """Render one page to PNG bytes, for the pages with nothing to extract."""
    with tempfile.TemporaryDirectory(prefix="miniagent-page-") as work:
        stem = Path(work) / "page"
        code, _, err = _run(
            ["pdftoppm", "-png", "-r", str(dpi), "-f", str(number),
             "-l", str(number), "-singlefile", str(pdf), str(stem)],
            RASTER_TIMEOUT, "pdftoppm",
        )
        target = stem.with_suffix(".png")
        if code != 0 or not target.is_file():
            raise DocumentError(_reason(f"cannot render page {number}", err))
        return target.read_bytes()


def to_pdf(path: Path) -> Path:
    """Turn an Office file into the PDF every other step in this module reads.

    LibreOffice rather than a format-specific parser, for two reasons: it
    renders the document the way its author saw it — charts, merged cells,
    headers — and it makes one pipeline out of every format. The conversion
    lands next to the original as `<id>.pdf` and is purged with it.
    """
    binary = shutil.which("soffice") or shutil.which("libreoffice")
    if binary is None:
        raise DocumentError(
            "this server cannot open Word, Excel or PowerPoint files: "
            "LibreOffice (soffice) is not installed"
        )
    target = path.with_suffix(".pdf")
    with tempfile.TemporaryDirectory(prefix="miniagent-lo-") as profile:
        # A private profile dir: a headless instance with no writable home
        # silently does nothing, and a shared profile collides with any
        # LibreOffice the user already has open.
        code, _, err = _run(
            [binary, "--headless", "--norestore", "--nolockcheck",
             f"-env:UserInstallation={Path(profile).as_uri()}",
             "--convert-to", "pdf", "--outdir", str(path.parent), str(path)],
            CONVERT_TIMEOUT, "soffice",
        )
    if not target.is_file():
        raise DocumentError(_reason("cannot convert this file to PDF", err))
    return target


# --------------------------------------------------------------------------- #
# Running the tools
# --------------------------------------------------------------------------- #


def _run(command: list[str], timeout: int, name: str) -> tuple[int, bytes, str]:
    """Run one command, turning the two boring failures into one exception.

    A missing binary and a hung process are both "this document cannot be
    read", and both would otherwise surface as a traceback in the turn.
    """
    try:
        completed = subprocess.run(
            command, capture_output=True, timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        raise DocumentError(f"{name} is not installed on this server") from None
    except subprocess.TimeoutExpired:
        raise DocumentError(f"{name} took longer than {timeout}s") from None
    return completed.returncode, completed.stdout, \
        completed.stderr.decode("utf-8", "replace").strip()


def _reason(prefix: str, stderr: str) -> str:
    """`prefix: last line of stderr`, because poppler is chatty above it."""
    detail = stderr.splitlines()[-1].strip() if stderr.strip() else ""
    return f"{prefix}: {detail}" if detail else prefix
