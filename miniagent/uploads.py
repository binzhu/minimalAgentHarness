"""Attachments to a turn: bytes on disk, a short id in the transcript.

Putting base64 in the message would mean carrying the same megabytes in three
places at once: the transcript the model is sent, the event stream every open
window listens to, and each `/transcript` fetch. Only the model needs the
bytes, and only while a request is being built. So the browser uploads the file
once, the transcript holds `{"type": "image", "id": "..."}` or
`{"type": "file", "id": "...", ...}`, the page renders `/image/<id>` or
`/file/<id>`, and the harness expands the reference at the provider boundary.

That last step is not avoidable: Ollama's OpenAI-compatible endpoint accepts
base64 images but will not fetch a URL of its own, so the wire form has to be
`data:image/...;base64,...`.

Two kinds live here. An image is stored and handed back as bytes. A document
is stored, classified page by page by `documents.py`, and handed back as text
parts for the pages that have a text layer and rendered PNGs for the ones that
do not — so a scan and a spreadsheet need no decision from the person
attaching them.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from collections import OrderedDict
from pathlib import Path

from . import documents
from .documents import Document, DocumentError

# What the page sends and the model can read. The browser re-encodes everything
# to JPEG through a canvas, so this list is mostly a guard against clients that
# do not: an iPhone's HEIC camera file, or anything else a vision encoder would
# choke on, is refused with a message that says so.
IMAGE_TYPES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}
_MIME_FOR_EXT = {ext: mime for mime, ext in IMAGE_TYPES.items()}

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_DOC_BYTES = 8 * 1024 * 1024
MAX_TURN_IMAGES = 4
MAX_TURN_FILES = 3

# How a document's pages reach the model. "auto" is the per-page verdict from
# classification; the other two are the one-click override, for the case where
# a page has a text layer that is technically readable and practically useless
# (a table of numbers, a column order `pdftotext` mangles).
DOC_MODES = {"auto", "text", "image"}

# What a client is allowed to send back. Checked before the filesystem is
# touched, so an id can never be a path: no separators, no `..`.
IMAGE_ID = re.compile(r"^[0-9a-f]{16}$")

# Decoded data URLs kept for the provider. A turn resends the whole transcript
# on every loop step, so re-encoding the same file a dozen times per turn is
# pure waste; a handful of entries is enough to cover a conversation's images.
_CACHE_SIZE = 16

# Rendered pages are the expensive ones: each is a 120 dpi PNG of a whole page,
# so only a few are worth holding, and a turn only ever needs the pages of the
# documents it is currently sending.
_PAGE_CACHE_SIZE = 8


class ImageError(ValueError):
    """The bytes are not an image this server is willing to store."""


class UploadStore:
    """A directory of uploads, the lookup ids refer to, and their classification."""

    def __init__(self, directory: Path | str) -> None:
        self.dir = Path(directory)
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._pages: OrderedDict[tuple[str, int], str] = OrderedDict()
        self._documents: dict[str, Document] = {}

    # -- writing ------------------------------------------------------------ #

    def save_data_url(self, value: str, name: str | None = None) -> dict:
        """Store one `data:...;base64,...` URL, as the page produces it."""
        header, sep, payload = value.partition(",")
        if not sep or not header.startswith("data:") or not header.endswith(";base64"):
            raise ImageError("expected a base64 data URL")
        mime = header[len("data:"):-len(";base64")].strip().lower()
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise ImageError("image payload is not valid base64") from None
        return self.save(data, mime, name)

    def save(self, data: bytes, mime: str, name: str | None = None) -> dict:
        """Write the bytes under a fresh id and describe them to the client.

        The kind comes from the bytes, never from `mime`: the page sends what
        the operating system called the file, and an empty saved-as type of
        `application/octet-stream` is normal for every Office document.
        """
        kind = documents.sniff(data)
        if kind is not None:
            return self._save_document(data, kind, name)
        return self._save_image(data, mime)

    def _save_image(self, data: bytes, mime: str) -> dict:
        if mime not in IMAGE_TYPES:
            if mime.startswith("image/"):
                raise ImageError(
                    f"unsupported image type {mime!r}; use png, jpeg, gif, or webp"
                )
            raise ImageError(
                f"unsupported file type {mime!r}; attach an image, PDF, Word,"
                " Excel or PowerPoint file"
            )
        if not data:
            raise ImageError("image is empty")
        if len(data) > MAX_IMAGE_BYTES:
            raise ImageError(
                f"image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB"
            )
        if not _looks_right(mime, data):
            raise ImageError(f"bytes do not look like {mime}")
        image_id = secrets.token_hex(8)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{image_id}.{IMAGE_TYPES[mime]}").write_bytes(data)
        return {
            "kind": "image",
            "id": image_id,
            "url": f"/image/{image_id}",
            "mime": mime,
            "bytes": len(data),
        }

    def _save_document(self, data: bytes, kind: str, name: str | None) -> dict:
        if not data:
            raise ImageError("document is empty")
        if len(data) > MAX_DOC_BYTES:
            raise ImageError(
                f"document is larger than {MAX_DOC_BYTES // (1024 * 1024)} MB"
            )
        doc_id = secrets.token_hex(8)
        label = _clean_name(name, kind)
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{doc_id}.{kind}"
        path.write_bytes(data)
        try:
            document = documents.classify(path, label, kind)
        except DocumentError:
            # A refused document must not be left behind for the next purge to
            # find: the client is about to be told it was not attached.
            path.unlink(missing_ok=True)
            path.with_suffix(".pdf").unlink(missing_ok=True)
            raise
        self._documents[doc_id] = document
        return {
            "kind": "document",
            "id": doc_id,
            "url": f"/file/{doc_id}",
            "name": label,
            "ext": kind,
            "mime": documents.MIME_FOR_KIND[kind],
            "bytes": len(data),
            "pages": document.count,
            "mode": document.mode,
            "summary": document.summary(),
        }

    def purge(self) -> None:
        """Forget every stored file: a reset transcript references none."""
        self._cache.clear()
        self._pages.clear()
        self._documents.clear()
        suffixes = set(IMAGE_TYPES.values()) | set(documents.MIME_FOR_KIND)
        try:
            entries = list(self.dir.iterdir())
        except OSError:
            return
        for path in entries:
            if path.suffix.lstrip(".") in suffixes and path.is_file():
                path.unlink(missing_ok=True)

    # -- reading ------------------------------------------------------------ #

    def lookup(self, image_id: str) -> tuple[Path, str] | None:
        """The file and content type behind an image id, or `None`."""
        if not isinstance(image_id, str) or not IMAGE_ID.match(image_id):
            return None
        for ext, mime in _MIME_FOR_EXT.items():
            path = self.dir / f"{image_id}.{ext}"
            if path.is_file():
                return path, mime
        return None

    def data_url(self, image_id: str) -> str | None:
        """The base64 form the model backend expects, cached per id."""
        cached = self._cache.get(image_id)
        if cached is not None:
            self._cache.move_to_end(image_id)
            return cached
        entry = self.lookup(image_id)
        if entry is None:
            return None
        path, mime = entry
        try:
            data = path.read_bytes()
        except OSError:
            return None
        url = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        self._cache[image_id] = url
        self._cache.move_to_end(image_id)
        while len(self._cache) > _CACHE_SIZE:
            self._cache.popitem(last=False)
        return url

    def document(self, doc_id: str) -> Document | None:
        """The classification of an earlier upload, or `None`."""
        if not isinstance(doc_id, str) or not IMAGE_ID.match(doc_id):
            return None
        return self._documents.get(doc_id)

    def file(self, doc_id: str) -> tuple[Path, str] | None:
        """The original bytes, so the transcript can link back to them.

        Not `document.pdf`: that is the converted copy for an Office file, and
        what the person attached is the `.docx` they can open again.
        """
        document = self.document(doc_id)
        if document is None:
            return None
        path = self.dir / f"{doc_id}.{document.kind}"
        if not path.is_file():
            return None
        return path, documents.MIME_FOR_KIND[document.kind]

    def describe(self, doc_id: str, mode: str = "auto") -> dict | None:
        """The transcript part for a document: what it is, and what it costs.

        `chars` and `raster` are carried in the part itself so the context
        report can charge the turn correctly without re-reading the file — the
        part is all the harness has to go on once the turn is running.
        """
        document = self.document(doc_id)
        if document is None or mode not in DOC_MODES:
            return None
        raster, textual = _plan(document, mode)
        return {
            "type": "file",
            "id": doc_id,
            "name": document.name,
            "kind": document.kind,
            "pages": document.count,
            "mode": mode,
            # `mode` is the choice, `read` is what it turned out to be: a chip
            # saying "8 pages · mixed" is worth more than one saying "auto".
            "read": document.mode if mode == "auto" else mode,
            "chars": sum(len(document.text[number - 1]) for number in textual),
            "raster": len(raster),
        }

    def document_parts(self, part: dict) -> list[dict]:
        """Expand one file part into the wire parts a provider understands.

        Pages that have text become text; pages that do not become a PNG each,
        with a one-line label so the model knows which page it is looking at.
        Order is preserved, because "see the table above" only means something
        if the pages arrive the way the document reads.
        """
        document = self.document(str(part.get("id") or ""))
        if document is None:
            return [{"type": "text",
                     "text": "[an attached document is no longer available]"}]
        mode = str(part.get("mode") or "auto")
        if mode not in DOC_MODES:
            mode = "auto"
        raster, textual = _plan(document, mode)
        out: list[dict] = []
        note = ""
        if raster:
            listed = ", ".join(str(number) for number in raster)
            note = (f" Pages {listed} have no usable text layer and are"
                    f" attached as images.")
        out.append({
            "type": "text",
            "text": (f'Attached document "{document.name}": {document.count} '
                     f"pages ({document.kind.upper()}).{note}"),
        })
        for number in range(1, document.count + 1):
            if number in raster:
                data = self._page_data_url(str(part.get("id")), document, number)
                label = f'— page {number} of {document.count}, as an image:'
                if data is None:
                    out.append({"type": "text",
                                "text": label + " (could not be rendered)"})
                else:
                    out.append({"type": "text", "text": label})
                    out.append({"type": "image_url",
                                "image_url": {"url": data}})
            else:
                body = document.text[number - 1].strip()
                if not body:
                    # Forced "text" on a page with none: say so rather than
                    # sending an empty label the model has to interpret.
                    body = "(this page has no extractable text)"
                out.append({
                    "type": "text",
                    "text": f"— page {number} of {document.count}:\n{body}",
                })
        return out

    def _page_data_url(self, doc_id: str, document: Document,
                       number: int) -> str | None:
        """One rendered page, base64'd and cached: rendering is the slow part."""
        key = (doc_id, number)
        cached = self._pages.get(key)
        if cached is not None:
            self._pages.move_to_end(key)
            return cached
        try:
            png = documents.raster(document.pdf, number)
        except DocumentError:
            return None
        url = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        self._pages[key] = url
        self._pages.move_to_end(key)
        while len(self._pages) > _PAGE_CACHE_SIZE:
            self._pages.popitem(last=False)
        return url


def _plan(document: Document, mode: str) -> tuple[list[int], list[int]]:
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


def _clean_name(name: str | None, kind: str) -> str:
    """A display name already stripped of anything a path or a quote could do."""
    text = (name or "").replace("\x00", " ").strip()
    text = re.sub(r"[\\/\r\n\t]+", " ", text)
    text = text[:120].strip()
    return text or f"document.{kind}"


def _looks_right(mime: str, data: bytes) -> bool:
    """Check the signature, not just the label the client attached to it."""
    if mime == "image/png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if mime == "image/jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if mime == "image/gif":
        return data.startswith((b"GIF87a", b"GIF89a"))
    if mime == "image/webp":
        return data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False
