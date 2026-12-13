"""Markdown and plain text — the one document format stored exactly as-is.

No conversion, no pages: the bytes are the document. Detection is deliberately
loose — anything that decodes as strict UTF-8 and holds no NUL byte is text —
because plain text counts as markdown (CommonMark says a paragraph is
markdown). The conservative checks are what keep this format from claiming
bytes another format owns:

* A NUL byte means binary; no text file contains one.
* Strict UTF-8 decode: a PDF, an OOXML zip or an OLE2 compound file all fail
  it (and their formats are detected before text anyway).
* The 1 MB cap: text attached to a conversation is meant to be read and sent
  to the model, which is a much smaller bill than a rasterised document.
"""

from __future__ import annotations

from pathlib import Path

from ..limits import MAX_TEXT_BYTES
from ..protocol import Format, Media

TEXT_MIME = "text/markdown"
PLAIN_MIME = "text/plain"


class TextMedia(Media):
    """One stored text file. The bytes are the document; there is nothing to
    classify, convert or paginate."""

    def __init__(self, name: str, kind: str, path: Path) -> None:
        super().__init__(name)
        self.kind = kind  # "md" or "txt", from the client's label
        self.path = path  # where the store wrote the bytes

    def summary(self) -> str:
        return "Markdown" if self.kind == "md" else "text file"

    def upload(self, attachment_id: str) -> dict:
        return {
            "kind": "document",
            "id": attachment_id,
            "url": f"/file/{attachment_id}",
            "name": self.name,
            "ext": self.kind,
            "summary": self.summary(),
        }

    def transcript_part(self, attachment_id: str,
                        mode: str = "auto") -> dict | None:
        # There is no reading mode for text: the file goes over whole.
        return {"type": "file", "id": attachment_id, "name": self.name,
                "kind": self.kind}

    def wire_parts(self, attachment_id: str, part: dict) -> list[dict]:
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            text = ""
        return [{"type": "text",
                 "text": text or "[the attached text file is no longer available]"}]


def _looks_like_text(data: bytes) -> bool:
    if not data or b"\x00" in data:
        return False
    try:
        data.decode("utf-8", "strict")
    except UnicodeDecodeError:
        return False
    return len(data) <= MAX_TEXT_BYTES


def _detect(data: bytes) -> bool:
    return _looks_like_text(data)


def _kind(name: str | None) -> str:
    """`.txt` keeps the plain mime; anything else the client called the file
    is markdown. The bytes are the same either way."""
    text = (name or "").lower()
    return "txt" if text.endswith(".txt") else "md"


def _load(path: Path, name: str) -> Media:
    # The stored suffix is the kind (the store writes `{id}.{fmt.kind}`), and
    # it survives a restart; the client's label does not.
    kind = "txt" if path.suffix == ".txt" else "md"
    return TextMedia(name, kind, path)


FORMATS = (
    Format(
        category="document",
        kind="md",
        mime=TEXT_MIME,
        label="Markdown",
        extensions=(".md", ".txt"),
        detect=_detect,
        load=_load,
    ),
)

__all__ = ["FORMATS", "TEXT_MIME", "PLAIN_MIME", "TextMedia"]