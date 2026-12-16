"""Message identity and checkpoint slicing for whole-chat extraction.

The transcript on disk can contain the newest sealed segment twice: once in
the archive and once at the front of the live transcript file. Extraction does
not care where a message came from, only that each one is processed once. These
helpers give messages a stable identity and turn a checkpoint into the tail
that still needs work.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

MAX_BATCH_CHARS = 12000
_PER_MESSAGE_CHARS = 2000


def message_key(message: dict) -> str:
    """A stable identity for one transcript message."""
    canonical = json.dumps(message, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    return hashlib.sha1(canonical.encode("utf-8")).hexdigest()


def message_time(message: dict) -> float | None:
    value = message.get("time")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def checkpoint_for(message: dict) -> dict:
    """The checkpoint value that means "this message is done"."""
    return {"hash": message_key(message), "time": message_time(message)}


def messages_after(messages: list[dict], checkpoint: dict | None) -> list[dict]:
    """Messages newer than the last successful pass.

    The hash is exact and wins. If it is gone (an old transcript was trimmed),
    fall back to the saved timestamp. If neither is usable, return everything:
    a duplicate pass is safer than silently losing memory.
    """
    if not checkpoint:
        return list(messages)
    wanted = checkpoint.get("hash")
    if isinstance(wanted, str) and wanted:
        for index in range(len(messages) - 1, -1, -1):
            if message_key(messages[index]) == wanted:
                return messages[index + 1:]
    last = checkpoint.get("time")
    if isinstance(last, bool) or not isinstance(last, (int, float)):
        return list(messages)
    return [message for message in messages
            if (message_time(message) or 0.0) > float(last)]


def batches(messages: list[dict], *,
            max_chars: int = MAX_BATCH_CHARS) -> list[list[dict]]:
    """Split oldest-first into batches that render within the prompt cap.

    A batch is cut only at a message boundary. A single huge message is kept
    whole here; the renderer truncates it to its per-message cap, so one large
    tool result cannot create an unbounded request.
    """
    limit = max(1000, int(max_chars))
    out: list[list[dict]] = []
    current: list[dict] = []
    used = 0
    for message in messages:
        size = _size(message)
        if current and used + size > limit:
            out.append(current)
            current = []
            used = 0
        current.append(message)
        used += size
        if used >= limit:
            out.append(current)
            current = []
            used = 0
    if current:
        out.append(current)
    return out


def _size(message: Any) -> int:
    if not isinstance(message, dict):
        return 0
    content = message.get("content")
    if isinstance(content, list):
        text = "".join(str(part.get("text") or "") for part in content
                       if isinstance(part, dict)
                       and part.get("type") in {"text", "file", "image"})
    else:
        text = str(content or "")
    calls = message.get("tool_calls") or []
    return min(len(text), _PER_MESSAGE_CHARS) + 32 + (32 * len(calls))


__all__ = [
    "MAX_BATCH_CHARS", "batches", "checkpoint_for", "message_key",
    "message_time", "messages_after",
]
