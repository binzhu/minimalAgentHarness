"""Word, Excel and PowerPoint — both OOXML and the older binary formats.

Every Office file takes the same road: LibreOffice renders it to PDF once, and
the paged classifier does the rest. The only format-specific knowledge here is
which bytes mean which application, which is two sniffers:

* OOXML (`.docx`, `.xlsx`, `.pptx`) is a zip whose entries name the app —
  `word/document.xml`, `xl/workbook.xml`, `ppt/presentation.xml`.
* Legacy (`.doc`, `.xls`, `.ppt`) is an OLE2 compound file whose directory
  names the main stream — `WordDocument`, `Workbook`, `PowerPoint Document`.

The client's label is never consulted: browsers disagree about `.docx` (some
say `application/octet-stream`), and a mislabelled file that reaches a parser
by its extension is how you get one format parsed as another.
"""

from __future__ import annotations

from pathlib import Path

from ..limits import DOC_MODES
from ..paged import OLE2_MAGIC, classify, ole_kind, ooxml_kind
from ..protocol import Format, Media

DOC_MIME = "application/msword"  # legacy Word 97-2003
XLS_MIME = "application/vnd.ms-excel"  # legacy Excel 97-2003
PPT_MIME = "application/vnd.ms-powerpoint"  # legacy PowerPoint 97-2003
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

_OOXML_KINDS = frozenset({"docx", "xlsx", "pptx"})

# kind -> (mime, label)
_OFFICE = {
    "doc": (DOC_MIME, "Word"),
    "docx": (DOCX_MIME, "Word"),
    "xls": (XLS_MIME, "Excel"),
    "xlsx": (XLSX_MIME, "Excel"),
    "ppt": (PPT_MIME, "PowerPoint"),
    "pptx": (PPTX_MIME, "PowerPoint"),
}


def _detect_ooxml(kind: str):
    def detect(data: bytes) -> bool:
        return data.startswith(b"PK\x03\x04") and ooxml_kind(data) == kind
    return detect


def _detect_ole(kind: str):
    def detect(data: bytes) -> bool:
        return data.startswith(OLE2_MAGIC) and ole_kind(data) == kind
    return detect


def _load(kind: str):
    def load(path: Path, name: str) -> Media:
        return classify(path, name, kind)
    return load


FORMATS = tuple(
    Format(
        category="document",
        kind=kind,
        mime=mime,
        label=label,
        extensions=(f".{kind}",),
        detect=(_detect_ooxml if kind in _OOXML_KINDS else _detect_ole)(kind),
        load=_load(kind),
        modes=DOC_MODES,
    )
    for kind, (mime, label) in _OFFICE.items()
)
