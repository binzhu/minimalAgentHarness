"""Durable knowledge for one user: append-only entries, derived index, hot tier.

Layout under `users/<user>/memory/knowledge/`:

    entries.jsonl   # raw log: one full entry per line, appended, never edited
    index.jsonl     # derived snapshot: active/superseded, counters, last_used
    hot.md          # always-injected bullets + manual pinned lines, capped

The raw log is the source of truth. `index.jsonl` is rebuilt from it whenever
it is missing or out of step, and `hot.md` is regenerated from the active
entries after every write. Entries are user-global: `chat_id` is provenance,
not a visibility filter. No model calls happen here — this module is pure file
logic and can be tested without a provider.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

KINDS = ("fact", "preference", "decision", "lesson")

# The hot tier leaves room in the 2 KB prompt injection for matched entries.
HOT_MAX_CHARS = 1600
MAX_TEXT_CHARS = 600

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _root_lock(root: Path) -> threading.RLock:
    key = str(root.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


_HEADER = "# Hot memory"
_PINNED = "# Pinned"
_GENERATED_LINE = re.compile(r"^- \[k-\d+\] ")
_ID = re.compile(r"^k-(\d+)$")
_TOKEN = re.compile(r"[a-z0-9]+")


def _now(now: float | None = None) -> str:
    stamp = datetime.now(timezone.utc) if now is None else \
        datetime.fromtimestamp(now, timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def _tokens(text: str) -> set[str]:
    return {token for token in _TOKEN.findall(str(text or "").lower())
            if len(token) >= 2 or token.isdigit()}


def _similarity(left: str, right: str) -> float:
    return _similarity_sets(_tokens(left), _tokens(right))


def _similarity_sets(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _normalize_key(value: str | None) -> str | None:
    if value is None:
        return None
    text = re.sub(r"[^a-z0-9._-]+", ".", str(value).strip().lower())
    text = text.strip("._-")
    return text[:80] or None


def _derived_key(topic: str, text: str) -> str:
    digest = hashlib.sha1(_norm_text(text).encode("utf-8")).hexdigest()[:8]
    topic_part = _normalize_key(topic) or "general"
    return f"{topic_part}:{digest}"


def _read_records(path: Path) -> list[dict]:
    """Read JSONL records, skipping blank or malformed lines."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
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


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text, encoding="utf-8")
    os.replace(temp, path)


def _derive_index(entries: list[dict],
                  last_used: dict[str, str | None] | None = None) -> list[dict]:
    """Replay the raw log into one current-state line per entry.

    `previous` names the entry this observation replaces or reinforces; the
    older entry keeps its line but is marked `superseded_by` and inactive.
    Replay tolerates a missing `previous` by matching an active key, so an
    index rebuilt from a hand-edited raw log still converges.
    """
    by_id: dict[str, dict] = {}
    active_by_key: dict[str, dict] = {}
    index: list[dict] = []
    used = last_used or {}
    for raw in entries:
        entry = dict(raw)
        previous = entry.get("previous")
        old = by_id.get(previous) if isinstance(previous, str) else None
        if old is None or not old.get("active"):
            old = None
            collision = active_by_key.get(entry.get("key"))
            if collision is not None and collision.get("active"):
                old = collision
        if old is not None:
            old["superseded_by"] = entry["id"]
            old["active"] = False
            same = _norm_text(old.get("text", "")) == _norm_text(entry.get("text", ""))
            entry["reinforcements"] = (
                int(old.get("reinforcements") or 1) + 1 if same else 1)
            entry["explicit"] = bool(old.get("explicit")) or bool(entry.get("explicit"))
        else:
            entry["reinforcements"] = 1
            entry["explicit"] = bool(entry.get("explicit"))
        entry["active"] = True
        entry["superseded_by"] = None
        entry["last_used"] = used.get(entry["id"])
        by_id[entry["id"]] = entry
        if entry.get("key"):
            active_by_key[entry["key"]] = entry
        index.append(entry)
    return index


class KnowledgeStore:
    """One user's global knowledge store (entries, index, hot file)."""

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root)
        self.entries_path = self.root / "entries.jsonl"
        self.index_path = self.root / "index.jsonl"
        self.hot_path = self.root / "hot.md"
        self._lock = _root_lock(self.root)

    # -- reading ------------------------------------------------------------ #

    def entries(self, active_only: bool = True) -> list[dict]:
        with self._lock:
            _, index = self._load_locked()
            if active_only:
                return [dict(entry) for entry in index if entry.get("active")]
            return [dict(entry) for entry in index]

    def get(self, entry_id: str) -> dict | None:
        with self._lock:
            _, index = self._load_locked()
            for entry in index:
                if entry.get("id") == entry_id:
                    return dict(entry)
        return None

    def search(self, query: str | None = None, topic: str | None = None,
               kind: str | None = None, limit: int = 10) -> list[dict]:
        """Active entries matching a keyword query, best first.

        Cheap token overlap only — no embeddings. Matching includes topic and
        key as well as text, so "gpu" finds a hardware entry even when the
        sentence says "graphics card".
        """
        with self._lock:
            _, index = self._load_locked()
        wanted_topic = str(topic).strip().lower() if topic else None
        wanted_kind = str(kind).strip().lower() if kind else None
        candidates = [
            entry for entry in index
            if entry.get("active")
            and (wanted_topic is None or str(entry.get("topic", "")).lower() == wanted_topic)
            and (wanted_kind is None or entry.get("kind") == wanted_kind)
        ]
        terms = _tokens(query or "")
        if not terms:
            candidates.sort(key=lambda e: (e.get("updated") or "", e.get("id") or ""),
                            reverse=True)
            return [dict(entry) for entry in candidates[:max(0, int(limit))]]

        scored: list[tuple[float, dict]] = []
        for entry in candidates:
            haystack = " ".join(str(entry.get(key) or "")
                                for key in ("topic", "key", "text", "value"))
            hay_tokens = _tokens(haystack)
            if not (terms & hay_tokens):
                continue
            score = 0.0
            for term in terms:
                if term in _tokens(str(entry.get("text") or "")):
                    score += 1.0
                elif term in _tokens(" ".join(str(entry.get(k) or "") for k in ("topic", "key", "value"))):
                    score += 2.0
                elif term in hay_tokens:
                    score += 0.5
            scored.append((score, entry))
        scored.sort(key=lambda pair: (pair[0], pair[1].get("updated") or "",
                                      pair[1].get("id") or ""), reverse=True)
        return [dict(entry) for _, entry in scored[:max(0, int(limit))]]

    def record_use(self, ids: Iterable[str], now: float | None = None) -> None:
        """Stamp `last_used` on entries that were retrieved."""
        wanted = {str(entry_id) for entry_id in ids if entry_id}
        if not wanted:
            return
        stamp = _now(now)
        with self._lock:
            _, index = self._load_locked()
            changed = False
            for entry in index:
                if entry.get("id") in wanted:
                    entry["last_used"] = stamp
                    changed = True
            if changed:
                self._write_index_locked(index)

    def hot_lines(self) -> list[str]:
        """Non-heading lines from `hot.md`, ready to inject."""
        try:
            text = self.hot_path.read_text(encoding="utf-8")
        except OSError:
            return []
        lines: list[str] = []
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("# "):
                continue
            lines.append(stripped)
        return lines

    # -- writing ------------------------------------------------------------ #

    def write(self, kind: str, text: str, *, topic: str = "general",
              key: str | None = None, value: Any = None, unit: str | None = None,
              as_of: str | None = None, chat_id: str | None = None,
              from_seg: int | None = None, to_seg: int | None = None,
              source: str = "turn", explicit: bool = False,
              group: str | None = None,
              now: float | None = None) -> tuple[dict, str]:
        """Append one observation and refresh the index and hot tier.

        Returns `(index_entry, action)` where action is one of `new`,
        `reinforced` or `superseded`. Raises `ValueError` for invalid input.
        """
        kind_value = str(kind or "").strip().lower()
        if kind_value not in KINDS:
            raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        body = " ".join(str(text or "").split())
        if not body:
            raise ValueError("text is empty")
        if len(body) > MAX_TEXT_CHARS:
            body = body[: MAX_TEXT_CHARS - 1].rstrip() + "…"
        topic_value = " ".join(str(topic or "general").lower().split())[:60] or "general"
        key_value = _normalize_key(key)
        value_value = value
        if value_value is not None and not isinstance(value_value, (str, int, float, bool)):
            value_value = str(value_value)
        unit_value = str(unit).strip() if unit not in (None, "") else None
        as_of_value = str(as_of).strip() if as_of not in (None, "") else None
        group_value = (str(group).strip().lower()
                       if group not in (None, "") else None)
        stamp = _now(now)

        with self._lock:
            raw = _read_records(self.entries_path)
            index = self._sync_index_locked(raw)
            active = [entry for entry in index if entry.get("active")]
            match = None
            if key_value is not None:
                match = next((entry for entry in active
                              if entry.get("key") == key_value), None)
            if match is None:
                normal = _norm_text(body)
                match = next(
                    (entry for entry in active
                     if str(entry.get("topic", "")).lower() == topic_value
                     and (_norm_text(entry.get("text", "")) == normal
                          or _similarity(entry.get("text", ""), body) >= 0.8)),
                    None,
                )
            if match is not None:
                previous = match.get("id")
                same = _norm_text(match.get("text", "")) == _norm_text(body)
                if key_value is None:
                    key_value = match.get("key")
                action = "reinforced" if same else "superseded"
            else:
                previous = None
                action = "new"
            if key_value is None:
                key_value = _derived_key(topic_value, body)

            number = 0
            for record in raw:
                found = _ID.match(str(record.get("id") or ""))
                if found:
                    number = max(number, int(found.group(1)))
            entry_id = f"k-{number + 1:04d}"
            entry = {
                "id": entry_id,
                "kind": kind_value,
                "topic": topic_value,
                "key": key_value,
                "text": body,
                "value": value_value,
                "unit": unit_value,
                "as_of": as_of_value,
                "chat_id": chat_id,
                "from_seg": from_seg,
                "to_seg": to_seg,
                "source": source,
                "group": group_value,
                "created": stamp,
                "updated": stamp,
                "previous": previous,
                "explicit": bool(explicit),
            }
            self.root.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with open(self.entries_path, "a", encoding="utf-8") as handle:
                handle.write(line)
            updated_raw = raw + [entry]
            last_used = {item.get("id"): item.get("last_used") for item in index
                         if item.get("last_used")}
            new_index = _derive_index(updated_raw, last_used)
            self._write_index_locked(new_index)
            self._rebuild_hot_locked(new_index)
            written = next(item for item in new_index if item.get("id") == entry_id)
            return dict(written), action

    def rebuild_hot(self) -> list[str]:
        with self._lock:
            _, index = self._load_locked()
            return self._rebuild_hot_locked(index)

    def dedupe(self, similarity: float = 0.8) -> dict[str, int]:
        """Remove duplicate active entries and rebuild the derived files.

        Two active entries are duplicates when they share a key, or share a
        topic and have equal or similar text (token overlap at or above
        `similarity`, the same test `write` uses). The newest entry in a group
        stays; older duplicates are removed from the raw log. `explicit` stays
        true when any duplicate was explicit. Returns `{"entries": count}`.
        """
        stats = {"entries": 0}
        with self._lock:
            raw = _read_records(self.entries_path)
            if not raw:
                return stats
            index = _read_records(self.index_path)
            last_used = {entry.get("id"): entry.get("last_used")
                         for entry in index if entry.get("last_used")}
            derived = _derive_index(raw, last_used)
            active = [entry for entry in derived if entry.get("active")]
            active.sort(key=lambda entry: entry.get("id") or "", reverse=True)
            raw_by_id = {str(record.get("id")): record for record in raw}
            by_key: dict[str, dict] = {}
            by_topic: dict[str, list[tuple[set[str], dict]]] = {}
            dropped: set[str] = set()
            for entry in active:
                entry_id = str(entry.get("id") or "")
                topic = str(entry.get("topic") or "").strip().lower()
                key = entry.get("key")
                tokens = _tokens(entry.get("text", ""))
                match = by_key.get(key) if key else None
                if match is None:
                    for other_tokens, other in by_topic.get(topic, []):
                        if _similarity_sets(tokens, other_tokens) >= similarity:
                            match = other
                            break
                if match is not None:
                    dropped.add(entry_id)
                    if entry.get("explicit") and not match.get("explicit"):
                        match["explicit"] = True
                        winner_raw = raw_by_id.get(str(match.get("id")))
                        if winner_raw is not None:
                            winner_raw["explicit"] = True
                    continue
                by_topic.setdefault(topic, []).append((tokens, entry))
                if key and key not in by_key:
                    by_key[key] = entry
            if not dropped:
                return stats
            kept = [record for record in raw
                    if str(record.get("id")) not in dropped]
            text = "".join(json.dumps(record, ensure_ascii=False) + "\n"
                           for record in kept)
            _atomic_write(self.entries_path, text)
            new_index = _derive_index(kept, last_used)
            self._write_index_locked(new_index)
            self._rebuild_hot_locked(new_index)
            stats["entries"] = len(dropped)
            return stats

    # -- internals ---------------------------------------------------------- #

    def _sync_index_locked(self, raw: list[dict] | None = None) -> list[dict]:
        """Load the index, rebuilding it from the raw log when out of step."""
        if raw is None:
            raw = _read_records(self.entries_path)
        index = _read_records(self.index_path)
        if [entry.get("id") for entry in index] != [entry.get("id") for entry in raw]:
            last_used = {entry.get("id"): entry.get("last_used")
                         for entry in index if entry.get("last_used")}
            index = _derive_index(raw, last_used)
            self._write_index_locked(index)
        return index

    def _load_locked(self) -> tuple[list[dict], list[dict]]:
        raw = _read_records(self.entries_path)
        index = self._sync_index_locked(raw)
        return raw, index

    def _write_index_locked(self, index: list[dict]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        text = "".join(json.dumps(entry, ensure_ascii=False) + "\n"
                       for entry in index)
        _atomic_write(self.index_path, text)

    def _rebuild_hot_locked(self, index: list[dict]) -> list[str]:
        pins: list[str] = []
        try:
            existing = self.hot_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            existing = []
        for line in existing:
            stripped = line.strip()
            if (not stripped or stripped in {_HEADER, _PINNED}
                    or _GENERATED_LINE.match(stripped) or stripped.startswith("# ")):
                continue
            pins.append(stripped)

        eligible = [
            entry for entry in index
            if entry.get("active")
            and (entry.get("explicit")
                 or int(entry.get("reinforcements") or 1) >= 2
                 or entry.get("kind") in {"preference", "decision"})
        ]

        def priority(entry: dict) -> tuple:
            return (
                bool(entry.get("explicit")),
                1 if entry.get("kind") in {"preference", "decision"} else 0,
                int(entry.get("reinforcements") or 1),
                entry.get("updated") or "",
                entry.get("id") or "",
            )

        eligible.sort(key=priority, reverse=True)
        bullets: list[str] = []
        used = 0
        for entry in eligible:
            text = " ".join(str(entry.get("text") or "").split())
            if not text:
                continue
            bullet = f"- [{entry.get('id')}] {text}"
            if used + len(bullet) + 1 > HOT_MAX_CHARS:
                continue
            bullets.append(bullet)
            used += len(bullet) + 1

        lines = [_HEADER, ""]
        lines.extend(bullets)
        if pins:
            lines.extend(["", _PINNED, *pins])
        text = "\n".join(lines).rstrip() + "\n"
        _atomic_write(self.hot_path, text)
        return bullets + pins


__all__ = ["KINDS", "KnowledgeStore", "HOT_MAX_CHARS"]
