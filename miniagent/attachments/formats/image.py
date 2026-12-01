"""Images: a file the model already reads, stored and served as bytes.

An image is the one kind of attachment with no classification step — a vision
encoder wants the pixels exactly as they are. The magic-byte check is not
paranoia: a `.png` that is really a HEIC from a phone, or an HTML document that
some server called `image/png`, is refused with a message that says so instead
of being handed to an encoder that will choke.
"""

from __future__ import annotations

from pathlib import Path

from ..protocol import Format, Media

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

_LABELS = {"png": "PNG", "jpg": "JPEG", "gif": "GIF", "webp": "WebP"}


class ImageMedia(Media):
    """One stored image. The model gets the bytes; the transcript gets an id."""

    def __init__(self, name: str, kind: str) -> None:
        super().__init__(name)
        self.kind = kind

    def summary(self) -> str:
        return f"{_LABELS.get(self.kind, self.kind)} image"

    def upload(self, attachment_id: str) -> dict:
        return {
            "kind": "image",
            "id": attachment_id,
            "url": f"/image/{attachment_id}",
        }

    def transcript_part(self, attachment_id: str,
                        mode: str = "auto") -> dict | None:
        return {"type": "image", "id": attachment_id}


def looks_right(mime: str, data: bytes) -> bool:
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


def _detect(mime: str):
    def detect(data: bytes) -> bool:
        return looks_right(mime, data)
    return detect


def _load(kind: str):
    def load(path: Path, name: str) -> Media:  # noqa: ARG001 - bytes already written
        return ImageMedia(name, kind)
    return load


FORMATS = tuple(
    Format(
        category="image",
        kind=kind,
        mime=mime,
        label=_LABELS[kind],
        extensions=(f".{kind}",),
        detect=_detect(mime),
        load=_load(kind),
    )
    for mime, kind in IMAGE_TYPES.items()
)
