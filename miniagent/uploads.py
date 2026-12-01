"""Images attached to a turn: bytes on disk, a short id in the transcript.

Putting base64 in the message would mean carrying the same megabytes in three
places at once: the transcript the model is sent, the event stream every open
window listens to, and each `/transcript` fetch. Only the model needs the bytes,
and only while a request is being built. So the browser uploads the file once,
the transcript holds `{"type": "image", "id": "..."}`, the page renders
`/image/<id>`, and the harness expands the reference into a data URL at the
provider boundary.

That last step is not avoidable: Ollama's OpenAI-compatible endpoint accepts
base64 images but will not fetch a URL of its own, so the wire form has to be
`data:image/...;base64,...`.
"""

from __future__ import annotations

import base64
import binascii
import re
import secrets
from collections import OrderedDict
from pathlib import Path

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
MAX_TURN_IMAGES = 4

# What a client is allowed to send back. Checked before the filesystem is
# touched, so an id can never be a path: no separators, no `..`.
IMAGE_ID = re.compile(r"^[0-9a-f]{16}$")

# Decoded data URLs kept for the provider. A turn resends the whole transcript
# on every loop step, so re-encoding the same file a dozen times per turn is
# pure waste; a handful of entries is enough to cover a conversation's images.
_CACHE_SIZE = 16


class ImageError(ValueError):
    """The bytes are not an image this server is willing to store."""


class ImageStore:
    """A directory of uploaded images, plus the lookup that ids refer to."""

    def __init__(self, directory: Path | str) -> None:
        self.dir = Path(directory)
        self._cache: OrderedDict[str, str] = OrderedDict()

    # -- writing ------------------------------------------------------------ #

    def save_data_url(self, value: str) -> dict:
        """Store one `data:image/...;base64,...` URL, as a canvas produces it."""
        header, sep, payload = value.partition(",")
        if not sep or not header.startswith("data:") or not header.endswith(";base64"):
            raise ImageError("expected a base64 data URL")
        mime = header[len("data:"):-len(";base64")].strip().lower()
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError):
            raise ImageError("image payload is not valid base64") from None
        return self.save(data, mime)

    def save(self, data: bytes, mime: str) -> dict:
        """Write the bytes under a fresh id and describe them to the client."""
        if mime not in IMAGE_TYPES:
            raise ImageError(
                f"unsupported image type {mime!r}; use png, jpeg, gif, or webp"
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
            "id": image_id,
            "url": f"/image/{image_id}",
            "mime": mime,
            "bytes": len(data),
        }

    def purge(self) -> None:
        """Forget every stored image: a reset transcript references none."""
        self._cache.clear()
        try:
            entries = list(self.dir.iterdir())
        except OSError:
            return
        for path in entries:
            if path.suffix.lstrip(".") in _MIME_FOR_EXT and path.is_file():
                path.unlink(missing_ok=True)

    # -- reading ------------------------------------------------------------ #

    def lookup(self, image_id: str) -> tuple[Path, str] | None:
        """The file and content type behind an id, or `None` if it is not ours."""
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
