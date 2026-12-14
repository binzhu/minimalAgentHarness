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

This module is the *paged* machine: PDF and every Office format share it. A
format that is not pages (an archive, a text file) does not come through here
at all — it is its own module in `formats/`, with its own `Media`.

There is no page cap: documents are bounded by bytes instead (`MAX_DOC_BYTES`
in limits.py), and every page still costs the model tokens, so the byte cap is
what keeps an accidental 200-page report from becoming an unasked-for bill.
"""

from __future__ import annotations

import base64
import io
import shutil
import subprocess
import tempfile
import zipfile
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path

from .limits import DOC_MODES
from .protocol import AttachmentError, Media

# --------------------------------------------------------------------------- #
# Limits and knobs
# --------------------------------------------------------------------------- #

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

# Rendered pages are the expensive ones: each is a 120 dpi PNG of a whole page,
# so only a few are worth holding, and a turn only ever needs the pages of the
# documents it is currently sending.
_PAGE_CACHE_SIZE = 8


@dataclass
class Page:
    """One page and the way it should reach the model."""

    number: int
    mode: str  # "text" | "image" — "image" means "no usable text layer"
    chars: int


class PagedMedia(Media):
    """A stored document, classified once when it was uploaded."""

    def __init__(self, name: str, kind: str, pdf: Path) -> None:
        super().__init__(name)
        self.kind = kind
        self.pdf = pdf  # the PDF that pdftotext and pdftoppm read
        self.pages: list[Page] = []
        self.text: list[str] = []  # per page; "" when unusable
        self._cache: OrderedDict[int, str] = OrderedDict()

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

    def modes(self) -> tuple[str, ...]:
        return DOC_MODES

    # -- what the client and the model receive ------------------------------ #

    def upload(self, attachment_id: str) -> dict:
        """The `/upload` payload: enough for the chip, nothing that costs tokens."""
        return {
            "kind": "document",
            "id": attachment_id,
            "url": f"/file/{attachment_id}",
            "name": self.name,
            "ext": self.kind,
            "pages": self.count,
            "mode": self.mode,
            "summary": self.summary(),
        }

    def transcript_part(self, attachment_id: str,
                        mode: str = "auto") -> dict | None:
        """The transcript part: what it is, and what it costs.

        `chars` and `raster` are carried in the part itself so the context
        report can charge the turn correctly without re-reading the file — the
        part is all the harness has to go on once the turn is running.
        """
        if mode not in DOC_MODES:
            return None
        raster, textual = plan(self, mode)
        return {
            "type": "file",
            "id": attachment_id,
            "name": self.name,
            "kind": self.kind,
            "pages": self.count,
            "mode": mode,
            # `mode` is the choice, `read` is what it turned out to be: a chip
            # saying "8 pages · mixed" is worth more than one saying "auto".
            "read": self.mode if mode == "auto" else mode,
            "chars": sum(len(self.text[number - 1]) for number in textual),
            "raster": len(raster),
        }

    def wire_parts(self, attachment_id: str, part: dict) -> list[dict]:
        """Expand one file part into the wire parts a provider understands.

        Pages that have text become text; pages that do not become a PNG each,
        with a one-line label so the model knows which page it is looking at.
        Order is preserved, because "see the table above" only means something
        if the pages arrive the way the document reads.
        """
        mode = str(part.get("mode") or "auto")
        if mode not in DOC_MODES:
            mode = "auto"
        raster, textual = plan(self, mode)
        out: list[dict] = []
        note = ""
        if raster:
            listed = ", ".join(str(number) for number in raster)
            note = (f" Pages {listed} have no usable text layer and are"
                    f" attached as images.")
        pages = "page" if self.count == 1 else "pages"
        where = (f" File for tools: {self._file_ref()}"
                 if self.kind == "pdf" else "")
        out.append({
            "type": "text",
            "text": (f'Attached document "{self.name}": {self.count} '
                     f"{pages} ({self.kind.upper()}).{note}{where}"),
        })
        for number in range(1, self.count + 1):
            if number in raster:
                data = self._page_data_url(number)
                label = f"— page {number} of {self.count}, as an image:"
                if data is None:
                    out.append({"type": "text",
                                "text": label + " (could not be rendered)"})
                else:
                    out.append({"type": "text", "text": label})
                    out.append({"type": "image_url",
                                "image_url": {"url": data}})
            else:
                body = self.text[number - 1].strip()
                if not body:
                    # Forced "text" on a page with none: say so rather than
                    # sending an empty label the model has to interpret.
                    body = "(this page has no extractable text)"
                out.append({
                    "type": "text",
                    "text": f"— page {number} of {self.count}:\n{body}",
                })
        return out

    def _file_ref(self) -> str:
        """The stored PDF's path, in the form a tool call takes.

        The model gets the page text, not the file, so a turn that asks to
        fill the form has no way to name it. This is that name: relative to
        the workspace (the server's cwd) when possible, else absolute.
        """
        pdf = self.pdf.resolve()
        try:
            return pdf.relative_to(Path.cwd().resolve()).as_posix()
        except ValueError:
            return pdf.as_posix()

    def _page_data_url(self, number: int) -> str | None:
        """One rendered page, base64'd and cached: rendering is the slow part."""
        cached = self._cache.get(number)
        if cached is not None:
            self._cache.move_to_end(number)
            return cached
        try:
            png = raster(self.pdf, number)
        except AttachmentError:
            return None
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        self._cache[number] = url
        self._cache.move_to_end(number)
        while len(self._cache) > _PAGE_CACHE_SIZE:
            self._cache.popitem(last=False)
        return url


# --------------------------------------------------------------------------- #
# Sniffing
# --------------------------------------------------------------------------- #


def ooxml_kind(data: bytes) -> str | None:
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


# A pre-OOXML Office file is an OLE2 compound document; its streams are named
# in the file's directory, stored as UTF-16 little endian. The main stream names
# the application, which is enough to tell Word from Excel from PowerPoint.
OLE2_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
_OLE2_KINDS = (
    ("WordDocument", "doc"),
    ("PowerPoint Document", "ppt"),
    ("Workbook", "xls"),  # Excel 97-2003
    ("Book", "xls"),  # Excel 5/95
)


def ole_kind(data: bytes) -> str | None:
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


# --------------------------------------------------------------------------- #
# Classification
# --------------------------------------------------------------------------- #


def classify(path: Path, name: str, kind: str) -> PagedMedia:
    """Read every page once and decide, page by page, text or pixels.

    The text is kept, not re-extracted later: the classification pass already
    has it, and the harness asks for the same pages again on every step of the
    turn (the whole transcript is resent each time).
    """
    pdf = path if kind == "pdf" else to_pdf(path)
    count = page_count(pdf)
    if count == 0:
        raise AttachmentError("document has no pages")
    document = PagedMedia(name=name, kind=kind, pdf=pdf)
    for number in range(1, count + 1):
        body = page_text(pdf, number)
        usable = is_text(body)
        document.pages.append(
            Page(number, "text" if usable else "image", len(body))
        )
        document.text.append(body if usable else "")
    return document


def page_count(pdf: Path) -> int:
    """How many pages, straight from `pdfinfo`'s header block."""
    code, out, err = _run(["pdfinfo", str(pdf)], TEXT_TIMEOUT, "pdfinfo")
    if code != 0:
        raise AttachmentError(_reason("cannot read this PDF", err))
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("Pages:"):
            try:
                return int(line.split(":", 1)[1].strip())
            except ValueError:
                break
    raise AttachmentError("cannot read this PDF: it reports no page count")


def page_text(pdf: Path, number: int) -> str:
    """One page's text layer, laid out the way it looks on the page."""
    code, out, err = _run(
        ["pdftotext", "-layout", "-enc", "UTF-8",
         "-f", str(number), "-l", str(number), str(pdf), "-"],
        TEXT_TIMEOUT, "pdftotext",
    )
    if code != 0:
        raise AttachmentError(_reason(f"cannot read page {number}", err))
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
            raise AttachmentError(_reason(f"cannot render page {number}", err))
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
        raise AttachmentError(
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
        raise AttachmentError(_reason("cannot convert this file to PDF", err))
    return target


def plan(document: PagedMedia, mode: str) -> tuple[list[int], list[int]]:
    """Which pages go as pixels and which as text, for one attachment."""
    if mode == "image":
        raster = list(range(1, document.count + 1))
    elif mode == "text":
        raster = []
    else:
        raster = document.raster_pages
    textual = [number for number in range(1, document.count + 1)
               if number not in raster]
    return raster, textual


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
        raise AttachmentError(f"{name} is not installed on this server") from None
    except subprocess.TimeoutExpired:
        raise AttachmentError(f"{name} took longer than {timeout}s") from None
    return completed.returncode, completed.stdout, \
        completed.stderr.decode("utf-8", "replace").strip()


def _reason(prefix: str, stderr: str) -> str:
    """`prefix: last line of stderr`, because poppler is chatty above it."""
    detail = stderr.splitlines()[-1].strip() if stderr.strip() else ""
    return f"{prefix}: {detail}" if detail else prefix
