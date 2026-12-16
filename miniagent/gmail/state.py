"""Gmail's durable state, kept apart from the token.

One small JSON file holds what must survive a restart:

* `history_id` — the Gmail cursor. It moves only after every message in the
  batch has been recorded in `processed`.
* `processed` — the recent message ids already handled. This is the real
  guard against duplicates: if the process dies before the cursor is saved,
  the next poll sees the same messages and skips the ones already here.
* `notified` — dedupe keys for user notifications, so a model retry or a
  repeated run cannot notify twice.
* `pending` — notifications that could not be delivered (chat busy); the next
  tick retries them.
* `last_model_run` — when the model triage pass last had its turn, so the
  slower model interval survives a restart.

The file is server-written state: a broken copy is recovered from, not fatal.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

MAX_PROCESSED = 2000
MAX_NOTIFIED = 1000


class GmailState:
    VERSION = 1

    def __init__(self, path: Path | str, max_processed: int = MAX_PROCESSED,
                 max_notified: int = MAX_NOTIFIED) -> None:
        self.path = Path(path)
        self.max_processed = max_processed
        self.max_notified = max_notified
        self._lock = threading.RLock()
        self._history_id: str | None = None
        self._processed: list[str] = []
        self._notified: list[str] = []
        self._pending: list[dict[str, str]] = []
        self._last_model_run: float | None = None
        self._load()

    # -- storage ------------------------------------------------------------- #

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            return
        cursor = payload.get("history_id")
        self._history_id = str(cursor) if cursor else None
        self._processed = [str(item) for item in _list(payload.get("processed"))]
        self._notified = [str(item) for item in _list(payload.get("notified"))]
        pending = payload.get("pending")
        self._pending = [
            {"key": str(entry.get("key") or ""),
             "text": str(entry.get("text") or "")}
            for entry in pending if isinstance(entry, dict) and entry.get("key")
        ] if isinstance(pending, list) else []
        last = payload.get("last_model_run")
        if isinstance(last, (int, float)) and not isinstance(last, bool):
            self._last_model_run = float(last)

    def _save(self) -> None:
        with self._lock:
            payload = {
                "version": self.VERSION,
                "history_id": self._history_id,
                "processed": self._processed,
                "notified": self._notified,
                "pending": self._pending,
                "last_model_run": self._last_model_run,
            }
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                temp = self.path.with_name(self.path.name + ".tmp")
                temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                                encoding="utf-8")
                os.replace(temp, self.path)
            except OSError:
                pass  # best effort: the cursor stays old, dedupe still holds

    # -- cursor -------------------------------------------------------------- #

    @property
    def history_id(self) -> str | None:
        with self._lock:
            return self._history_id

    def set_history_id(self, value: str | None) -> None:
        with self._lock:
            self._history_id = str(value) if value else None
            self._save()

    def cursor(self) -> str | None:
        return self.history_id

    def set_cursor(self, value: str | None) -> None:
        self.set_history_id(value)

    # -- processed ----------------------------------------------------------- #

    def is_processed(self, message_id: str) -> bool:
        with self._lock:
            return str(message_id) in self._processed

    def mark_processed(self, message_id: str) -> None:
        key = str(message_id)
        with self._lock:
            if key not in self._processed:
                self._processed.append(key)
                del self._processed[:-self.max_processed]
            self._save()

    # -- model pass ---------------------------------------------------------- #

    @property
    def last_model_run(self) -> float | None:
        with self._lock:
            return self._last_model_run

    def set_last_model_run(self, value: float | None) -> None:
        with self._lock:
            self._last_model_run = float(value) if value is not None else None
            self._save()

    # -- notifications ------------------------------------------------------- #

    def was_notified(self, key: str) -> bool:
        with self._lock:
            return str(key) in self._notified

    def mark_notified(self, key: str) -> None:
        value = str(key)
        with self._lock:
            if value not in self._notified:
                self._notified.append(value)
                del self._notified[:-self.max_notified]
            self._pending = [item for item in self._pending
                             if item.get("key") != value]
            self._save()

    def add_pending(self, key: str, text: str) -> None:
        value = str(key)
        with self._lock:
            if any(item.get("key") == value for item in self._pending):
                return
            self._pending.append({"key": value, "text": str(text)})
            self._save()

    def pending(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(item) for item in self._pending]

    def remove_pending(self, key: str) -> None:
        value = str(key)
        with self._lock:
            kept = [item for item in self._pending if item.get("key") != value]
            if len(kept) != len(self._pending):
                self._pending = kept
                self._save()


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []
