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

This store knows about ids, paths, the image cache and the limits. It does not
know what a PDF is: each format's `Media` answers "what part is this?" and "how
does it expand?", which is why adding a kind cannot break the store.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from .limits import DOC_MODES, MAX_DOC_BYTES, MAX_IMAGE_BYTES
from .protocol import AttachmentError, Format, Media
from .registry import FORMATS, find, labels

# What a client is allowed to send back. Checked before the filesystem is
# touched, so an id can never be a path: no separators, no `..`.
ATTACHMENT_ID = re.compile(r"^[0-9a-f]{16}$")

# Decoded data URLs kept for the provider. A turn resends the whole transcript
# on every loop step, so re-encoding the same file a dozen times per turn is
# pure waste; a handful of entries is enough to cover a conversation's images.
_CACHE_SIZE = 16

# Every kind this server can write to disk. Used by purge, which has no
# attachment objects to ask after a restart.
SUFFIXES = frozenset(fmt.kind for fmt in FORMATS)
IMAGE_MIMES = frozenset(fmt.mime for fmt in FORMATS if fmt.category == "image")


@dataclass
class _Entry:
    format: Format
    media: Media
    path: Path


class UploadStore:
    """A directory of uploads, the lookup ids refer to, and their kinds."""

    def __init__(self, directory: Path | str) -> None:
        self.dir = Path(directory)
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._entries: dict[str, _Entry] = {}

    # -- writing ------------------------------------------------------------ #

    def save_data_url(self, value: str, name: str | None = None) -> dict:
        """Store one `data:...;base64,...` URL, as the page produces it."""
        header, sep, payload = value.partition(",")
        if not sep or not header.startswith("data:") or not header.endswith(";base64"):
            raise AttachmentError("expected a base64 data URL")
        mime = header[len("data:"):-len(";base64")].strip().lower()
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise AttachmentError("payload is not valid base64") from None
        return self.save(data, mime, name)

    def save(self, data: bytes, mime: str, name: str | None = None) -> dict:
        """Write the bytes under a fresh id and describe them to the client.

        The kind comes from the bytes, never from `mime`: the page sends what
        the operating system called the file, and an empty saved-as type of
        `application/octet-stream` is normal for every Office document.
        """
        if not data:
            raise AttachmentError("file is empty")
        fmt = find(data)
        if fmt is None:
            raise AttachmentError(_unsupported(mime))
        limit = MAX_IMAGE_BYTES if fmt.category == "image" else MAX_DOC_BYTES
        if len(data) > limit:
            what = "image" if fmt.category == "image" else "document"
            raise AttachmentError(f"{what} is larger than {limit // (1024 * 1024)} MB")
        if fmt.category == "image" and mime in IMAGE_MIMES and mime != fmt.mime:
            # The bytes win over the label, but a client that says "png" and
            # sends a JPEG is confused enough to tell about it.
            raise AttachmentError(f"bytes do not look like {mime}")

        attachment_id = secrets.token_hex(8)
        self.dir.mkdir(parents=True, exist_ok=True)
        path = self.dir / f"{attachment_id}.{fmt.kind}"
        path.write_bytes(data)
        try:
            media = fmt.load(path, _clean_name(name, fmt.kind))
        except AttachmentError:
            # A refused document must not be left behind for the next purge to
            # find: the client is about to be told it was not attached.
            path.unlink(missing_ok=True)
            path.with_suffix(".pdf").unlink(missing_ok=True)
            raise
        self._entries[attachment_id] = _Entry(fmt, media, path)
        return {**media.upload(attachment_id), "mime": fmt.mime, "bytes": len(data)}

    def purge(self) -> None:
        """Forget every stored file: a reset transcript references none."""
        self.retain(())

    def retain(self, keep: Iterable[str]) -> int:
        """Keep the files these ids name and delete the rest.

        Called at startup with the ids of a restored transcript: a previous
        process may have left files that nothing refers to any more, and those
        are unreachable by definition. Returns how many files went.
        """
        wanted = set(keep)
        self._cache.clear()
        self._entries = {
            attachment_id: entry for attachment_id, entry in self._entries.items()
            if attachment_id in wanted
        }
        try:
            entries = list(self.dir.iterdir())
        except OSError:
            return 0
        removed = 0
        for path in entries:
            if not path.is_file() or path.suffix.lstrip(".") not in SUFFIXES:
                continue
            if path.stem in wanted:
                continue
            path.unlink(missing_ok=True)
            removed += 1
        return removed

    # -- reading ------------------------------------------------------------ #

    def lookup(self, image_id: str) -> tuple[Path, str] | None:
        """The file and content type behind an image id, or `None`."""
        entry = self._entry(image_id)
        if entry is None or entry.format.category != "image":
            return None
        return entry.path, entry.format.mime

    def data_url(self, image_id: str) -> str | None:
        """The base64 form the model backend expects, cached per id."""
        cached = self._cache.get(image_id)
        if cached is not None:
            self._cache.move_to_end(image_id)
            return cached
        entry = self._entry(image_id)
        if entry is None or entry.format.category != "image":
            return None
        try:
            data = entry.path.read_bytes()
        except OSError:
            return None
        url = (f"data:{entry.format.mime};base64,"
               f"{base64.b64encode(data).decode('ascii')}")
        self._cache[image_id] = url
        self._cache.move_to_end(image_id)
        while len(self._cache) > _CACHE_SIZE:
            self._cache.popitem(last=False)
        return url

    def document(self, doc_id: str) -> Media | None:
        """The loaded document behind an id, or `None` when it is not one."""
        entry = self._entry(doc_id)
        if entry is None or entry.format.category != "document":
            return None
        return entry.media

    def file(self, doc_id: str) -> tuple[Path, str] | None:
        """The original bytes, so the transcript can link back to them.

        Not `document.pdf`: that is the converted copy for an Office file, and
        what the person attached is the `.docx` they can open again.
        """
        entry = self._entry(doc_id)
        if entry is None or entry.format.category != "document":
            return None
        if not entry.path.is_file():
            return None
        return entry.path, entry.format.mime

    def describe(self, doc_id: str, mode: str = "auto") -> dict | None:
        """The transcript part for a document: what it is, and what it costs."""
        if mode not in DOC_MODES:
            return None
        media = self.document(doc_id)
        if media is None:
            return None
        return media.transcript_part(doc_id, mode)

    def document_parts(self, part: dict) -> list[dict]:
        """Expand one file part into the wire parts a provider understands."""
        doc_id = str(part.get("id") or "")
        media = self.document(doc_id)
        if media is None:
            return [{"type": "text",
                     "text": "[an attached document is no longer available]"}]
        return media.wire_parts(doc_id, part)

    # -- internals ---------------------------------------------------------- #

    def _entry(self, attachment_id: str) -> _Entry | None:
        if not isinstance(attachment_id, str) or not ATTACHMENT_ID.match(attachment_id):
            return None
        entry = self._entries.get(attachment_id)
        if entry is not None:
            return entry
        return self._index(attachment_id)

    def _index(self, attachment_id: str) -> _Entry | None:
        """Rebuild one entry from disk, for a transcript that outlived us.

        The messages on disk hold ids, not bytes, so after a restart the store
        has to be able to answer for an id it never saw written. It does that
        by sniffing the file again — cheap for an image, a conversion for an
        Office document — which is why it happens on first use rather than for
        every file at startup.
        """
        try:
            paths = sorted(self.dir.glob(f"{attachment_id}.*"))
        except OSError:
            return None
        for path in paths:
            try:
                data = path.read_bytes()
            except OSError:
                continue
            fmt = find(data)
            # `{id}.pdf` beside `{id}.docx` is the converted copy, not the
            # attachment: the original is the file whose suffix is its kind.
            if fmt is None or path.suffix.lstrip(".") != fmt.kind:
                continue
            try:
                media = fmt.load(path, path.name)
            except AttachmentError:
                continue
            entry = _Entry(fmt, media, path)
            self._entries[attachment_id] = entry
            return entry
        return None


def _clean_name(name: str | None, kind: str) -> str:
    """A display name already stripped of anything a path or a quote could do."""
    text = (name or "").replace("\x00", " ").strip()
    text = re.sub(r"[\\/\r\n\t]+", " ", text)
    text = text[:120].strip()
    return text or f"document.{kind}"


def _unsupported(mime: str) -> str:
    if mime.startswith("image/"):
        return (f"unsupported image type {mime!r}; use "
                f"{_join([label.lower() for label in labels('image')])}")
    return f"unsupported file type {mime!r}; attach {_attach_list()}"


def _attach_list() -> str:
    return _join(["an image"] + labels("document")) + " file"


def _join(items: list[str]) -> str:
    if not items:
        return ""
    if len(items) == 1:
        return items[0]
    return ", ".join(items[:-1]) + " or " + items[-1]
