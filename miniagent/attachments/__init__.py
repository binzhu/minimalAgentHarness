"""Attachments: what a turn may carry besides text.

Three layers, each one replaceable without the others:

* `protocol` — what a format *is* (recognise bytes, load a `Media`).
* `formats/` — one module per kind, discovered by folder.
* `store` — ids, paths, limits and the caches; knows no format.

`registry.capabilities()` is what the browser reads, so the page never keeps a
second copy of the format list. Want zip? Add `formats/zip.py` with a `FORMATS`
tuple. Want a stricter limit? `limits.py`. Nothing else moves.
"""

from .limits import (
    DOC_MODES,
    MAX_DOC_BYTES,
    MAX_IMAGE_BYTES,
    MAX_TURN_FILES,
    MAX_TURN_IMAGES,
)
from .protocol import AttachmentError, Format, Media
from .registry import FORMATS, capabilities, documents, find, images, labels
from .store import UploadStore

__all__ = [
    "AttachmentError",
    "DOC_MODES",
    "FORMATS",
    "Format",
    "MAX_DOC_BYTES",
    "MAX_IMAGE_BYTES",
    "MAX_TURN_FILES",
    "MAX_TURN_IMAGES",
    "Media",
    "UploadStore",
    "capabilities",
    "documents",
    "find",
    "images",
    "labels",
]
