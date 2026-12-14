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
import json
import re
import secrets
from collections import OrderedDict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from . import heic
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

# The mimes one format claims per stored suffix. A format may cover more than
# one extension with one kind — markdown and plain text share a kind, kept
# apart only by what the client called the file — so the mime the bytes are
# served under comes from here, not from the format's single `mime`.
_KIND_MIMES = {
    "md": ("text/markdown", "text/plain"),
}


def _mime_for(kind: str, name: str | None) -> str:
    """What to serve bytes stored under `kind` back as, given the file name."""
    mimes = _KIND_MIMES.get(kind)
    if not mimes:
        return ""
    if (name or "").lower().endswith(".txt"):
        return mimes[1]
    return mimes[0]


@dataclass
class _Entry:
    format: Format
    media: Media
    path: Path
    # What the bytes are served back as. Usually the format's own mime; a
    # format covering more than one extension (markdown and plain text) picks
    # it per file from the display name.
    mime: str = ""


class UploadStore:
    """A directory of uploads, the lookup ids refer to, and their kinds."""

    def __init__(self, directory: Path | str) -> None:
        self.dir = Path(directory)
        self._cache: OrderedDict[str, str] = OrderedDict()
        self._entries: dict[str, _Entry] = {}
        # Display names, from the upload that wrote the file. Not part of the
        # bytes, so an entry re-indexed from disk after a restart has none;
        # `name()` falls back to the stored path's name then.
        self._names: dict[str, str] = {}
        # The display names themselves are not in the bytes either, so they are
        # written beside the file and read back by `_index` after a restart.
        self._names_path = self.dir / "names.json"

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
        if heic.is_heic(data):
            # A phone photo arrives as taken and is converted here, once: the
            # cap is checked against the bytes that arrived, the store keeps
            # the JPEG every renderer and the model can read. The cap goes
            # first — decoding a huge photo only to refuse it is work for
            # nothing.
            if len(data) > MAX_IMAGE_BYTES:
                raise AttachmentError(
                    f"image is larger than {MAX_IMAGE_BYTES // (1024 * 1024)} MB")
            data = heic.to_jpeg(data)
            mime = "image/jpeg"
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
        display = getattr(media, "name", "") or _clean_name(name, fmt.kind)
        self._names[attachment_id] = display
        self._remember_name(attachment_id, display)
        mime = _mime_for(fmt.kind, display) or fmt.mime
        self._entries[attachment_id] = _Entry(fmt, media, path, mime)
        return {**media.upload(attachment_id), "mime": mime, "bytes": len(data)}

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
        kept = {key: value for key, value in self._names.items()
                if key in wanted}
        self._names = kept
        if kept:
            self._write_names(kept)
        else:
            self._names_path.unlink(missing_ok=True)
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
        return entry.path, entry.mime or entry.format.mime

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
        return entry.path, entry.mime or entry.format.mime

    def name(self, doc_id: str) -> str | None:
        """The display name behind a document id, or `None` when unknown.

        The name comes from the upload that wrote the file; an entry re-indexed
        from disk after a restart has none of its own, so the stored path's
        name (`<id>.<ext>`) is the fallback.
        """
        entry = self._entry(doc_id)
        if entry is None or entry.format.category != "document":
            return None
        return self._names.get(doc_id) or entry.path.name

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
            mime = _mime_for(fmt.kind, path.name) or fmt.mime
            entry = _Entry(fmt, media, path, mime)
            self._entries[attachment_id] = entry
            known = self._known_names()
            display = known.get(attachment_id)
            if display:
                self._names[attachment_id] = display
                # The stored bytes keep the kind suffix, so a `.txt` re-indexed
                # from disk would otherwise come back as markdown. The name is
                # the witness of what the client called the file.
                mime = _mime_for(entry.format.kind, display) or entry.format.mime
                if mime != entry.mime:
                    entry.mime = mime
            return entry
        return None

    # -- display names ------------------------------------------------------- #

    def _known_names(self) -> dict[str, str]:
        try:
            raw = json.loads(self._names_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        return {str(key): str(value) for key, value in raw.items()}

    def _remember_name(self, attachment_id: str, display: str) -> None:
        names = self._known_names()
        names[attachment_id] = display
        self._names[attachment_id] = display
        self._write_names(names)

    def _write_names(self, names: dict[str, str] | None = None) -> None:
        data = names if names is not None else self._names
        try:
            self._names_path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass  # a name is cosmetic; losing it must not lose the upload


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
