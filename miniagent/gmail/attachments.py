"""Email attachments: find them in a message, decode, save and serve.

One job: turn Gmail's MIME tree into a small list of attachment records, turn
one downloaded base64url payload into bytes, and keep saved files under a
stable key so a re-download replaces the old copy. No Gmail calls and no HTTP
here; the caller supplies the message, the data and the directory.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

KEY = re.compile(r"^[0-9a-f]{16,32}$")
_MIME = re.compile(r"^[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+$")
_EXT = re.compile(r"^[a-z0-9]{1,8}$")


@dataclass(frozen=True)
class AttachmentInfo:
    """One attachment part named in a message's MIME tree."""

    attachment_id: str
    filename: str
    mime: str
    size: int


@dataclass(frozen=True)
class SavedAttachment:
    """A downloaded attachment written under the user's attachments folder."""

    key: str
    filename: str
    mime: str
    size: int
    path: Path


def list_attachments(message: dict) -> list[AttachmentInfo]:
    """Every part of a Gmail message that can be downloaded."""
    payload = message.get("payload") if isinstance(message, dict) else None
    if not isinstance(payload, dict):
        return []
    found: list[AttachmentInfo] = []
    seen: set[str] = set()
    _collect(payload, found, seen)
    return found


def find_attachment(infos: list[AttachmentInfo],
                    attachment_id: str) -> AttachmentInfo | None:
    wanted = str(attachment_id or "").strip()
    for info in infos:
        if info.attachment_id == wanted:
            return info
    return None


def resolve_attachment(fresh: list[AttachmentInfo],
                       cached: list[AttachmentInfo],
                       attachment_id: str) -> AttachmentInfo | None:
    """Fresh info for `attachment_id`, tolerating Gmail's new ids.

    Gmail can give the same part a new attachment id on each message fetch.
    Match by exact id first, then by the part's position in the earlier list.
    """
    info = find_attachment(fresh, attachment_id)
    if info is not None:
        return info
    if not cached:
        return None
    old = find_attachment(cached, attachment_id)
    if old is None:
        return None
    index = list(cached).index(old)
    return fresh[index] if 0 <= index < len(fresh) else None


def decode_attachment(response: dict) -> bytes:
    """Bytes from Gmail's `attachments.get` object (`data` is base64url)."""
    if not isinstance(response, dict):
        raise ValueError("Gmail sent an attachment that is not an object")
    data = response.get("data")
    if not isinstance(data, str) or not data.strip():
        raise ValueError("Gmail sent an attachment with no data")
    raw = data.strip().replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        return base64.b64decode(raw)
    except (binascii.Error, ValueError):
        raise ValueError("Gmail sent attachment data that is not base64") from None


def save_attachment(directory: Path | str, message_id: str,
                    info: AttachmentInfo, data: bytes) -> SavedAttachment:
    """Write the bytes and a small name/mime record under a stable key."""
    directory = Path(directory)
    key = _key(message_id, info.attachment_id)
    ext = _extension(info.filename)
    path = directory / (f"{key}.{ext}" if ext else key)
    meta_path = directory / f"{key}.json"
    directory.mkdir(parents=True, exist_ok=True)
    # Replace any earlier copy of this same attachment; its old suffix may
    # differ if the sender renamed the part.
    for old in directory.glob(f"{key}.*"):
        if old == meta_path or old.suffix == ".json":
            continue
        if old != path:
            old.unlink(missing_ok=True)
    path.write_bytes(data)
    meta = {"filename": info.filename, "mime": info.mime, "size": len(data),
            "message_id": message_id}
    meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return SavedAttachment(key=key, filename=info.filename, mime=info.mime,
                           size=len(data), path=path)


def read_attachment(directory: Path | str, key: str
                    ) -> tuple[Path, str, str] | None:
    """`(path, filename, mime)` for a saved key, or `None` when unknown."""
    if not isinstance(key, str) or not KEY.match(key):
        return None
    directory = Path(directory)
    try:
        meta = json.loads((directory / f"{key}.json").read_text(
            encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict):
        return None
    filename = str(meta.get("filename") or f"attachment-{key}")
    mime = safe_mime(str(meta.get("mime") or ""))
    for path in sorted(directory.glob(f"{key}.*")):
        if path.suffix == ".json" or not path.is_file():
            continue
        return path, filename, mime
    return None


def safe_mime(mime: str) -> str:
    """A Content-Type value that cannot break the response headers."""
    value = str(mime or "").strip()
    return value if _MIME.match(value) else "application/octet-stream"


def content_disposition(filename: str) -> str:
    """`attachment` header with an ASCII fallback and the exact UTF-8 name."""
    name = clean_filename(filename)
    fallback = name.encode("ascii", "replace").decode("ascii")
    fallback = fallback.replace("\\", "_").replace('"', "'")
    encoded = quote(name, safe="")
    return (f'attachment; filename="{fallback}"; '
            f"filename*=UTF-8''{encoded}")


def clean_filename(name: str) -> str:
    """Strip path separators, control characters and a leading dot."""
    text = str(name or "").replace("\x00", " ")
    text = re.sub(r"[\\/\r\n\t]+", " ", text)
    text = "".join(ch for ch in text if ch.isprintable())
    text = re.sub(r"\s+", " ", text).strip(" .")
    text = text[:120].strip(" .")
    return text or "attachment"


def human_size(size: int) -> str:
    """A short size label: bytes, KB or MB."""
    try:
        value = int(size)
    except (TypeError, ValueError):
        return "unknown size"
    if value < 1024:
        return f"{value} B"
    if value < 1024 * 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value / (1024 * 1024):.1f} MB"


def _key(message_id: str, attachment_id: str) -> str:
    digest = hashlib.sha256(
        f"{message_id}\x00{attachment_id}".encode("utf-8")).hexdigest()
    return digest[:24]


def _extension(filename: str) -> str:
    suffix = Path(str(filename or "")).suffix.lower().lstrip(".")
    return suffix if _EXT.match(suffix) else ""


def _collect(part: dict[str, Any], found: list[AttachmentInfo],
             seen: set[str]) -> None:
    body = part.get("body") if isinstance(part.get("body"), dict) else {}
    attachment_id = body.get("attachmentId")
    if isinstance(attachment_id, str) and attachment_id:
        if attachment_id not in seen:
            seen.add(attachment_id)
            filename = _part_filename(part, len(found) + 1)
            mime = safe_mime(str(part.get("mimeType") or ""))
            try:
                size = int(body.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            found.append(AttachmentInfo(
                attachment_id=attachment_id,
                filename=filename,
                mime=mime,
                size=max(0, size),
            ))
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _collect(child, found, seen)


def _part_filename(part: dict[str, Any], index: int) -> str:
    name = str(part.get("filename") or "").strip()
    if not name:
        name = _disposition_filename(part, index)
    return clean_filename(name)


def _disposition_filename(part: dict[str, Any], index: int) -> str:
    for item in part.get("headers") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("name") or "").lower() != "content-disposition":
            continue
        value = str(item.get("value") or "")
        match = re.search(r'filename="?([^";]+)', value, re.IGNORECASE)
        if match:
            return match.group(1)
    return f"attachment-{index}"


__all__ = [
    "AttachmentInfo",
    "SavedAttachment",
    "clean_filename",
    "content_disposition",
    "decode_attachment",
    "find_attachment",
    "human_size",
    "list_attachments",
    "read_attachment",
    "resolve_attachment",
    "safe_mime",
    "save_attachment",
]
