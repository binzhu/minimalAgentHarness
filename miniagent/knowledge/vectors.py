"""Derived vector cache for knowledge entries.

`vectors.jsonl` lives beside the store and is rebuildable from the entries:
one line per active entry with the model name, a hash of the text and the
vector. It is never the source of truth; deleting the file only costs one
re-embedding pass. An entry whose text, id or model no longer matches its
record is embedded again. Embed failures only log and leave keyword matching
in charge.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

from ..log import log
from .embed import EmbeddingClient, cosine

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def text_hash(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8")).hexdigest()


class VectorStore:
    """One knowledge store's vector cache, keyed by entry id."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.path = self.root / "vectors.jsonl"
        self._lock = _lock_for(self.path)

    def ensure(self, entries: list[dict], client: EmbeddingClient) -> dict[str, list[float]]:
        """Vectors for the active entries, embedding only missing or stale ones.

        Returns the vectors that are available. On an embed failure the
        already-cached vectors are returned and the rest are left for the
        next call.
        """
        with self._lock:
            records = self._read()
        by_id = {str(record.get("id")): record for record in records
                 if isinstance(record.get("id"), str)}
        vectors: dict[str, list[float]] = {}
        pending: list[tuple[str, str, str]] = []
        active_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("active", True):
                continue
            entry_id = str(entry.get("id") or "")
            text = str(entry.get("text") or "")
            if not entry_id or not text:
                continue
            active_ids.add(entry_id)
            digest = text_hash(text)
            record = by_id.get(entry_id)
            if (record is not None and record.get("hash") == digest
                    and record.get("model") == client.model
                    and isinstance(record.get("vector"), list)):
                vectors[entry_id] = record["vector"]
            else:
                pending.append((entry_id, text, digest))

        if not pending:
            return vectors
        try:
            fresh = client.embed([text for _, text, _ in pending])
        except Exception as exc:  # noqa: BLE001 - keyword fallback handles it
            log(f"knowledge: embedding failed ({type(exc).__name__}: {exc})")
            return vectors
        for (entry_id, _text, digest), vector in zip(pending, fresh):
            rounded = [round(float(value), 6) for value in vector]
            vectors[entry_id] = rounded
            by_id[entry_id] = {
                "id": entry_id, "hash": digest,
                "model": client.model, "vector": rounded,
            }
        records = [by_id[entry_id] for entry_id in sorted(active_ids)
                   if entry_id in by_id]
        with self._lock:
            self._write(records)
        return vectors

    def similarities(self, entries: list[dict], query: str,
                     client: EmbeddingClient) -> dict[str, float]:
        """Cosine score for every active entry against `query`; {} on failure."""
        if not str(query or "").strip():
            return {}
        vectors = self.ensure(entries, client)
        if not vectors:
            return {}
        try:
            query_vector = client.embed([query])[0]
        except Exception as exc:  # noqa: BLE001 - keyword fallback handles it
            log(f"knowledge: query embedding failed "
                f"({type(exc).__name__}: {exc})")
            return {}
        return {entry_id: cosine(query_vector, vector)
                for entry_id, vector in vectors.items()}

    # -- storage ------------------------------------------------------------ #

    def _read(self) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        records: list[dict] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict) and isinstance(value.get("id"), str):
                records.append(value)
        return records

    def _write(self, records: list[dict[str, Any]]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(record, ensure_ascii=False) + "\n"
                       for record in records)
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(text, encoding="utf-8")
        os.replace(temp, self.path)


__all__ = ["VectorStore", "text_hash"]
