"""TCX activity files (Garmin Training Center XML).

Uploads carry the file as-is. The transcript keeps an attachment id and the
model sees the XML text, capped, with the id in the header so it can call
`record_swim` on that attachment.
"""

from __future__ import annotations

from pathlib import Path

from ..protocol import Format, Media

TCX_MIME = "application/vnd.garmin.tcx+xml"
_WIRE_CHARS = 8000
_MARKER = b"TrainingCenterDatabase"


class TcxMedia(Media):
    """One uploaded TCX file, stored as plain text/XML."""

    kind = "tcx"
    mime = TCX_MIME

    def __init__(self, name: str, path: Path) -> None:
        super().__init__(name)
        self.path = path

    def summary(self) -> str:
        return "TCX activity"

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
        return {"type": "file", "id": attachment_id, "name": self.name,
                "kind": self.kind}

    def wire_parts(self, attachment_id: str, part: dict) -> list[dict]:
        try:
            text = self.path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        header = (f'File: {self.name} (TCX activity, '
                  f'attachment_id {attachment_id})\n')
        body = text.strip() or "[the attached TCX file is no longer available]"
        if len(body) > _WIRE_CHARS:
            body = (body[:_WIRE_CHARS].rstrip() +
                    f"\n[... TCX cut at {_WIRE_CHARS} chars; the whole file "
                    "is saved on the server ...]")
        return [{"type": "text", "text": header + body}]


def _detect(data: bytes) -> bool:
    head = data[:8192]
    return _MARKER in head and data.lstrip()[:1] == b"<"


def _load(path: Path, name: str) -> Media:
    return TcxMedia(name, path)


FORMATS = (
    Format(
        category="document",
        kind="tcx",
        mime=TCX_MIME,
        label="TCX",
        extensions=(".tcx",),
        detect=_detect,
        load=_load,
    ),
)

__all__ = ["FORMATS", "TCX_MIME", "TcxMedia"]
