"""Read ID3 tags from an MP3 file held in memory.

`parse_id3(prefix, suffix)` takes the start of a file and its last 128 bytes
and returns a plain dict of tag fields. It reads ID3v2 (version 2.2, 2.3 and
2.4) and falls back to ID3v1. It never writes tags.
"""

from __future__ import annotations

from typing import Any

_FRAME_NAMES = {
    # ID3v2.3 / v2.4
    "TIT2": "title", "TPE1": "artist", "TPE2": "album_artist",
    "TALB": "album", "TYER": "year", "TDRC": "year", "TRCK": "track",
    "TPOS": "disc", "TCON": "genre", "TCOM": "composer",
    # ID3v2.2
    "TT2": "title", "TP1": "artist", "TP2": "album_artist",
    "TAL": "album", "TYE": "year", "TRK": "track",
    "TPA": "disc", "TCO": "genre", "TCM": "composer",
}


def _syncsafe(data: bytes) -> int:
    value = 0
    for byte in data[:4]:
        value = (value << 7) | (byte & 0x7F)
    return value


def _decode_text(payload: bytes) -> str:
    if not payload:
        return ""
    encoding = payload[0]
    body = payload[1:]
    try:
        if encoding == 0:
            text = body.decode("latin-1")
        elif encoding == 1:
            text = body.decode("utf-16")
        elif encoding == 2:
            text = body.decode("utf-16-be")
        elif encoding == 3:
            text = body.decode("utf-8")
        else:
            text = body.decode("latin-1")
    except UnicodeDecodeError:
        text = body.decode("latin-1", "replace")
    parts = [part.strip("\x00 ").strip() for part in text.split("\x00")]
    return " / ".join(part for part in parts if part)


def _parse_v2(data: bytes) -> dict[str, str]:
    tags: dict[str, str] = {}
    if len(data) < 10 or data[:3] != b"ID3":
        return tags
    major = data[3]
    flags = data[5]
    end = 10 + _syncsafe(data[6:10])
    offset = 10
    if flags & 0x40 and end <= len(data):
        if major == 4:
            offset += _syncsafe(data[10:14])
        elif major == 3:
            offset += 4 + int.from_bytes(data[10:14], "big")
    pos = offset
    while pos < min(end, len(data)):
        if major == 2:
            if pos + 6 > len(data):
                break
            frame_id = data[pos:pos + 3]
            size = int.from_bytes(data[pos + 3:pos + 6], "big")
            header = 6
        else:
            if pos + 10 > len(data):
                break
            frame_id = data[pos:pos + 4]
            raw_size = data[pos + 4:pos + 8]
            size = _syncsafe(raw_size) if major == 4 else int.from_bytes(raw_size, "big")
            header = 10
        if not frame_id.strip(b"\x00") or not all(
                48 <= byte <= 57 or 65 <= byte <= 90 for byte in frame_id):
            break
        name = _FRAME_NAMES.get(frame_id.decode("ascii", "ignore"))
        payload = data[pos + header:pos + header + size]
        if name and frame_id.startswith(b"T") and payload:
            value = _decode_text(payload)
            if value and name not in tags:
                tags[name] = value
        pos += header + size
        if size <= 0:
            break
    return tags


def _parse_v1(suffix: bytes) -> dict[str, str]:
    tags: dict[str, str] = {}
    if len(suffix) < 128 or suffix[-128:-125] != b"TAG":
        return tags
    block = suffix[-128:]
    fields = (
        ("title", block[3:33]), ("artist", block[33:63]),
        ("album", block[63:93]), ("year", block[93:97]),
    )
    for name, raw in fields:
        value = raw.split(b"\x00", 1)[0].decode("latin-1", "replace").strip()
        if value:
            tags[name] = value
    comment = block[97:127].split(b"\x00", 1)[0].decode("latin-1", "replace").strip()
    if comment:
        tags["comment"] = comment
    return tags


def parse_id3(prefix: bytes, suffix: bytes = b"") -> dict[str, str]:
    """Return ID3 tag fields found in the file's head and tail bytes."""
    tags = _parse_v2(prefix)
    for key, value in _parse_v1(suffix).items():
        tags.setdefault(key, value)
    return tags


def describe_tags(path: str, tags: dict[str, Any]) -> str:
    """Render tag fields as the tool's text answer."""
    if not tags:
        return (f'No ID3 tags found in "{path}" (the file may not be an MP3 '
                "or has no tags).")
    order = ("title", "artist", "album_artist", "album", "year", "track",
             "disc", "genre", "composer", "comment")
    lines = [f'ID3 tags for "{path}":']
    for key in order:
        if key in tags:
            lines.append(f"- {key}: {tags[key]}")
    for key in sorted(set(tags) - set(order)):
        lines.append(f"- {key}: {tags[key]}")
    return "\n".join(lines)


__all__ = ["describe_tags", "parse_id3"]
