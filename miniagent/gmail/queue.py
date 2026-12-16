"""Durable queue of mail waiting for the model triager.

The fast poller does only code work: it skips one-time codes and ads, cleans
the body, and appends the other mail here. A slower model pass drains this
queue on its own interval (default every 2 hours), one email at a time.

The file lives beside `state.json` under `users/<user>/gmail/`, so a restart
keeps waiting mail. A mail id is queued at most once; the entry holds only
what triage needs, never a one-time code.
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .message import Email


def entry_for(email: Email, text: str, now: float | None = None) -> dict[str, Any]:
    """One queue entry from an `Email` and its cleaned body text."""
    stamp = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(
        now, timezone.utc)
    return {
        "message_id": email.id,
        "thread_id": email.thread_id,
        "sender": email.sender,
        "recipients": email.recipients,
        "subject": email.subject,
        "date": email.date.isoformat() if email.date else None,
        "date_text": email.date_text,
        "text": text,
        "queued_at": stamp.isoformat(timespec="seconds"),
    }


def email_from(entry: dict[str, Any]) -> Email:
    """Rebuild the small `Email` view that triage and apply need."""
    raw_date = entry.get("date")
    when = None
    if isinstance(raw_date, str) and raw_date.strip():
        try:
            when = datetime.fromisoformat(raw_date)
        except ValueError:
            when = None
    message_id = str(entry.get("message_id") or "")
    return Email(
        id=message_id,
        thread_id=str(entry.get("thread_id") or message_id),
        sender=str(entry.get("sender") or ""),
        recipients=str(entry.get("recipients") or ""),
        subject=str(entry.get("subject") or ""),
        date=when,
        date_text=str(entry.get("date_text") or ""),
        body="",
        is_html=False,
    )


class EmailQueue:
    """JSON queue of mail waiting for the model pass."""

    VERSION = 1

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        if not isinstance(payload, dict):
            return
        items = payload.get("items")
        if not isinstance(items, list):
            return
        self._items = [
            dict(item) for item in items
            if isinstance(item, dict) and item.get("message_id")
        ]

    def _save(self) -> None:
        payload = {"version": self.VERSION, "items": self._items}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(self.path.name + ".tmp")
            temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                            encoding="utf-8")
            os.replace(temp, self.path)
        except OSError:
            pass  # best effort: the ids stay in the queue for the next run

    def items(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._items]

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def add(self, entry: dict[str, Any]) -> bool:
        message_id = str(entry.get("message_id") or "").strip()
        if not message_id:
            return False
        with self._lock:
            if any(str(item.get("message_id")) == message_id
                   for item in self._items):
                return False
            self._items.append(dict(entry))
            self._save()
        return True

    def remove(self, message_id: str) -> bool:
        key = str(message_id or "")
        with self._lock:
            kept = [item for item in self._items
                    if str(item.get("message_id")) != key]
            if len(kept) == len(self._items):
                return False
            self._items = kept
            self._save()
        return True
