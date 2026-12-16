"""Per-chat knowledge checkpoints.

A checkpoint names the last message a completed extraction pass covered. It is
advanced even when the pass saved no entries, so quiet chats are not re-read on
every idle timer. A failed model call leaves it alone and the next pass retries.

The file lives beside the user's knowledge entries:

    users/<user>/memory/knowledge/checkpoints.json

All instances for the same file share one lock, because the idle timer, the
startup/daily worker and a tool call can run in different threads.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .history import checkpoint_for

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CheckpointStore:
    """One user's chat checkpoints, written atomically as one small JSON file."""

    VERSION = 1

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.path = self.root / "checkpoints.json"
        self._lock = _lock_for(self.path)

    def get(self, chat_id: str) -> dict | None:
        with self._lock:
            return self._read().get(str(chat_id))

    def all(self) -> dict[str, dict]:
        with self._lock:
            return {key: dict(value) for key, value in self._read().items()}

    def set(self, chat_id: str, message: dict) -> dict:
        """Record one completed message for this chat."""
        value = checkpoint_for(message)
        value["updated"] = _now()
        with self._lock:
            chats = self._read()
            chats[str(chat_id)] = value
            self._write(chats)
        return dict(value)

    def clear(self, chat_id: str | None = None) -> None:
        with self._lock:
            if chat_id is None:
                chats: dict[str, dict] = {}
            else:
                chats = self._read()
                chats.pop(str(chat_id), None)
            self._write(chats)

    # -- storage ------------------------------------------------------------ #

    def _read(self) -> dict[str, dict]:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        chats = payload.get("chats") if isinstance(payload, dict) else None
        if not isinstance(chats, dict):
            return {}
        clean: dict[str, dict] = {}
        for chat_id, value in chats.items():
            if not isinstance(chat_id, str) or not isinstance(value, dict):
                continue
            clean[chat_id] = dict(value)
        return clean

    def _write(self, chats: dict[str, dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {"version": self.VERSION, "chats": chats}
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        os.replace(temp, self.path)


__all__ = ["CheckpointStore"]
