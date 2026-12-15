"""The email handling folder: records, orders and quarantine, as JSONL.

All three live under one folder in the user's memory:

    users/<user>/memory/email/records.jsonl    # informational mail, one line each
    users/<user>/memory/email/orders.jsonl     # order confirmations
    users/<user>/memory/email/quarantine.jsonl # low-confidence mail for manual review

JSONL so `grep` works and an append never rewrites earlier lines. Nothing
prunes these files: they are the durable record of what the mailbox handled.
Quarantine holds only the parsed summary and reason; the caller keeps the raw
body (and any one-time code) out of it.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

KINDS = ("records", "orders", "quarantine")


class EmailRecords:
    """Append-only JSONL files under `users/<user>/memory/email/`."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    def path(self, kind: str) -> Path:
        if kind not in KINDS:
            raise ValueError(f"unknown record kind: {kind!r}")
        return self.root / f"{kind}.jsonl"

    def append(self, kind: str, entry: dict[str, Any]) -> dict[str, Any]:
        item = dict(entry)
        item.setdefault("recorded_at",
                        datetime.now(timezone.utc).isoformat(timespec="seconds"))
        line = json.dumps(item, ensure_ascii=False, default=str)
        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            with self.path(kind).open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        return item

    def record(self, entry: dict[str, Any]) -> dict[str, Any]:
        return self.append("records", entry)

    def order(self, entry: dict[str, Any]) -> dict[str, Any]:
        return self.append("orders", entry)

    def quarantine(self, entry: dict[str, Any]) -> dict[str, Any]:
        return self.append("quarantine", entry)

    def read(self, kind: str) -> list[dict[str, Any]]:
        target = self.path(kind)
        try:
            lines = target.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        items: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                items.append(value)
        return items

    def records(self) -> list[dict[str, Any]]:
        return self.read("records")

    def orders(self) -> list[dict[str, Any]]:
        return self.read("orders")

    def quarantined(self) -> list[dict[str, Any]]:
        return self.read("quarantine")
