"""PDF: the one document format that needs no conversion.

Everything else in `paged.py` exists to turn a file into what this format
already is, so the handler is deliberately thin — recognise the header, hand
the path to the shared classifier.
"""

from __future__ import annotations

from pathlib import Path

from ..limits import DOC_MODES
from ..paged import PagedMedia, classify
from ..protocol import Format, Media

PDF_MIME = "application/pdf"


def _detect(data: bytes) -> bool:
    return data.startswith(b"%PDF-")


def _load(path: Path, name: str) -> Media:
    return classify(path, name, "pdf")


FORMATS = (
    Format(
        category="document",
        kind="pdf",
        mime=PDF_MIME,
        label="PDF",
        extensions=(".pdf",),
        detect=_detect,
        load=_load,
        modes=DOC_MODES,
    ),
)

__all__ = ["FORMATS", "PDF_MIME", "PagedMedia"]
