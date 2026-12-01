"""The one table of formats, and the one place the browser learns about them.

`FORMATS` is in detection order. `capabilities()` is the same data in display
order plus the limits, which is what `/capabilities` returns and what lets the
page stop hand-maintaining a copy of `DOCUMENT_TYPES` in JavaScript.

Lookup is `find()`: first format whose `detect` accepts the bytes. Nothing here
knows about storage; that is `store.py`.
"""

from __future__ import annotations

from .formats import FORMATS
from .limits import (
    MAX_DOC_BYTES,
    MAX_IMAGE_BYTES,
    MAX_TURN_FILES,
    MAX_TURN_IMAGES,
)
from .protocol import Format

# Display order for the attachment chip and the picker hint: the order a person
# expects to read them, not the order the modules happened to load.
_LABEL_RANK = {"PDF": 0, "Word": 1, "Excel": 2, "PowerPoint": 3}


def find(data: bytes) -> Format | None:
    """The format that claims these bytes, or `None` if nothing does."""
    for fmt in FORMATS:
        if fmt.detect(data):
            return fmt
    return None


def images() -> tuple[Format, ...]:
    return tuple(fmt for fmt in FORMATS if fmt.category == "image")


def documents() -> tuple[Format, ...]:
    docs = (fmt for fmt in FORMATS if fmt.category == "document")
    return tuple(sorted(
        docs,
        key=lambda fmt: (_LABEL_RANK.get(fmt.label, 99), fmt.label, fmt.kind),
    ))


def labels(category: str) -> list[str]:
    """Distinct labels in display order: `["PDF", "Word", "Excel", "PowerPoint"]`."""
    source = images() if category == "image" else documents()
    seen: list[str] = []
    for fmt in source:
        if fmt.label not in seen:
            seen.append(fmt.label)
    return seen


def capabilities() -> dict:
    """Everything the browser needs to stop guessing: formats, extensions, limits."""
    return {
        "images": {
            "mimes": [fmt.mime for fmt in images()],
            "extensions": [ext for fmt in images() for ext in fmt.extensions],
            "labels": labels("image"),
        },
        "documents": [fmt.capability() for fmt in documents()],
        "limits": {
            "max_image_bytes": MAX_IMAGE_BYTES,
            "max_document_bytes": MAX_DOC_BYTES,
            "max_turn_images": MAX_TURN_IMAGES,
            "max_turn_files": MAX_TURN_FILES,
        },
    }
