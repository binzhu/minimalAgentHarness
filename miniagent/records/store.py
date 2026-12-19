"""Dated records for one user in a single SQLite file.

Layout: `users/<user>/memory/records.db`

    entities  one row per thing tracked: canonical name, kind, display, aliases
    records   one row per dated value or event: entity, attribute, value, date

Aliases live beside the records so a phrase like "my truck" resolves in one
lookup. The store is pure SQLite logic: no model calls and no prompt text.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Iterator

KINDS = ("person", "vehicle", "device", "property", "place", "item", "other")
MAX_ENTITIES = 30
MAX_HISTORY = 50
MAX_NOTE_CHARS = 1000
MAX_ALIASES = 30

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()
_STOPWORDS = frozenset({
    "my", "the", "a", "an", "of", "our", "his", "her", "their", "its",
    "this", "that",
})
_NUMBER = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?)$")
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLUG_BAD = re.compile(r"[^a-z0-9_.-]+")


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm_phrase(value: Any) -> str:
    text = " ".join(str(value or "").strip().lower().split())
    return text.strip(".,;:!?")


def _norm_attr(value: Any) -> str:
    text = _norm_phrase(value)
    text = re.sub(r"[\s-]+", "_", text)
    return _SLUG_BAD.sub("", text).strip("_")


def _slug(value: str) -> str:
    text = re.sub(r"\s+", "_", value.strip().lower())
    text = _SLUG_BAD.sub("", text)
    return text.strip("_")


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]+", str(text or "").lower())
    return {word for word in words if word not in _STOPWORDS}


def _split_value(value: Any) -> tuple[float | None, str | None]:
    """A plain number goes to value_num; anything else is short text."""
    if value is None:
        raise ValueError("value is empty")
    if isinstance(value, bool):
        return None, "true" if value else "false"
    if isinstance(value, (int, float)):
        number = float(value)
        if number != number or number in (float("inf"), float("-inf")):
            return None, str(value)
        return number, None
    text = str(value).strip()
    if not text:
        raise ValueError("value is empty")
    if _NUMBER.match(text):
        return float(text.replace(",", "")), None
    return None, text


def _check_date(value: Any) -> str:
    if value in (None, ""):
        return date.today().isoformat()
    text = str(value).strip()
    if not _DAY.match(text):
        raise ValueError(f"date must be YYYY-MM-DD, got {text!r}")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"date is not a real day: {text!r}") from None
    return text


def _row(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


class RecordStore:
    """One SQLite file: dated records plus the entity/alias list."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _lock_for(self.path)
        with self._lock, self._db() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            self._create(conn)
            self._seed(conn)

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _create(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS entities (
                name TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                display TEXT NOT NULL,
                aliases TEXT NOT NULL DEFAULT '[]',
                created_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entity TEXT NOT NULL,
                attribute TEXT NOT NULL,
                value_num REAL,
                value_text TEXT,
                unit TEXT,
                date TEXT NOT NULL,
                note TEXT,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS records_entity_attr_date
                ON records(entity, attribute, date);
            """
        )

    def _seed(self, conn: sqlite3.Connection) -> None:
        count = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        if count:
            return
        conn.execute(
            "INSERT INTO entities(name, kind, display, aliases, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            ("me", "person", "Me", json.dumps(["me", "myself"]), _now()),
        )

    # -- entity helpers ---------------------------------------------------- #

    def _entities(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        rows = conn.execute(
            "SELECT name, kind, display, aliases, created_at FROM entities "
            "ORDER BY name"
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = _row(row)
            try:
                aliases = json.loads(item.get("aliases") or "[]")
            except (TypeError, ValueError):
                aliases = []
            if not isinstance(aliases, list):
                aliases = []
            item["aliases"] = [str(alias) for alias in aliases]
            out.append(item)
        return out

    @staticmethod
    def _exact(entities: list[dict[str, Any]],
               phrase: str) -> dict[str, Any] | None:
        for entity in entities:
            if phrase == entity["name"].lower():
                return entity
            if phrase == str(entity.get("display") or "").lower():
                return entity
            if phrase in entity["aliases"]:
                return entity
        return None

    @staticmethod
    def _score(phrase: str, entity: dict[str, Any]) -> int:
        wanted = _tokens(phrase)
        if not wanted:
            return 0
        have = _tokens(entity["name"]) | _tokens(entity.get("display") or "")
        for alias in entity["aliases"]:
            have |= _tokens(alias)
        return len(wanted & have)

    def _ordered(self, entities: list[dict[str, Any]],
                 phrase: str) -> list[dict[str, Any]]:
        scored = [(self._score(phrase, entity), entity) for entity in entities]
        close = sorted((pair for pair in scored if pair[0] > 0),
                       key=lambda pair: (-pair[0], pair[1]["name"]))
        rest = sorted((pair for pair in scored if pair[0] == 0),
                      key=lambda pair: pair[1]["name"])
        return [entity for _, entity in (close + rest)][:MAX_ENTITIES]

    # -- public reads ------------------------------------------------------ #

    def entities(self) -> list[dict[str, Any]]:
        with self._lock, self._db() as conn:
            return self._entities(conn)

    def latest(self, entity: str, attribute: str | None = None) -> dict[str, Any]:
        """Newest record per attribute for one entity."""
        phrase = _norm_phrase(entity)
        if not phrase:
            raise ValueError("entity is empty")
        attr = _norm_attr(attribute) if attribute not in (None, "") else None
        with self._lock, self._db() as conn:
            entities = self._entities(conn)
            match = self._exact(entities, phrase)
            if match is None:
                return {"status": "unknown_entity", "input": phrase,
                        "entities": self._ordered(entities, phrase)}
            rows = conn.execute(
                "SELECT * FROM records WHERE entity = ? "
                "ORDER BY date DESC, id DESC",
                (match["name"],),
            ).fetchall()
            records = [_row(row) for row in rows]
            attributes = sorted({record["attribute"] for record in records})
            if attr is not None:
                records = [r for r in records if r["attribute"] == attr]
                if not records:
                    return {"status": "unknown_attribute", "entity": match,
                            "attribute": attr, "attributes": attributes}
            if not records:
                return {"status": "no_records", "entity": match,
                        "attributes": []}
            if attr is None:
                seen: set[str] = set()
                picked: list[dict[str, Any]] = []
                for record in records:
                    if record["attribute"] in seen:
                        continue
                    seen.add(record["attribute"])
                    picked.append(record)
                records = picked
            return {"status": "ok", "entity": match, "records": records,
                    "attributes": attributes}

    def history(self, entity: str, attribute: str | None = None,
                limit: int = 10) -> dict[str, Any]:
        """Records newest first, with the change between numeric rows."""
        phrase = _norm_phrase(entity)
        if not phrase:
            raise ValueError("entity is empty")
        attr = _norm_attr(attribute) if attribute not in (None, "") else None
        try:
            wanted = int(limit)
        except (TypeError, ValueError):
            raise ValueError(f"limit must be a number, got {limit!r}") from None
        wanted = max(1, min(wanted, MAX_HISTORY))
        with self._lock, self._db() as conn:
            entities = self._entities(conn)
            match = self._exact(entities, phrase)
            if match is None:
                return {"status": "unknown_entity", "input": phrase,
                        "entities": self._ordered(entities, phrase)}
            rows = conn.execute(
                "SELECT * FROM records WHERE entity = ? "
                "ORDER BY date ASC, id ASC",
                (match["name"],),
            ).fetchall()
            records = [_row(row) for row in rows]
            attributes = sorted({record["attribute"] for record in records})
            if attr is not None:
                records = [r for r in records if r["attribute"] == attr]
                if not records:
                    return {"status": "unknown_attribute", "entity": match,
                            "attribute": attr, "attributes": attributes}
            if not records:
                return {"status": "no_records", "entity": match,
                        "attributes": []}
            shown = records[-wanted:]
            for index, record in enumerate(shown):
                record["change"] = None
                if index == 0:
                    continue
                prev = shown[index - 1]
                if (record.get("value_num") is not None
                        and prev.get("value_num") is not None):
                    record["change"] = round(
                        record["value_num"] - prev["value_num"], 6)
            shown.reverse()
            return {"status": "ok", "entity": match, "records": shown,
                    "attributes": attributes}

    def dedupe(self) -> dict[str, int]:
        """Remove exact duplicate record rows and duplicate entity aliases.

        Two records are duplicates when every stored field matches, including
        entity, attribute, value, unit, date and note; the first row stays.
        An alias is dropped when it repeats another alias of the same entity or
        is already owned by another entity. Returns counts removed.
        """
        stats = {"records": 0, "aliases": 0}
        with self._lock, self._db() as conn:
            rows = conn.execute(
                "SELECT id, entity, attribute, value_num, value_text, unit, "
                "date, note FROM records ORDER BY id ASC"
            ).fetchall()
            seen: set[tuple] = set()
            drop: list[int] = []
            for row in rows:
                key = (row["entity"], row["attribute"], row["value_num"],
                       row["value_text"], row["unit"], row["date"],
                       row["note"])
                if key in seen:
                    drop.append(row["id"])
                else:
                    seen.add(key)
            for record_id in drop:
                conn.execute("DELETE FROM records WHERE id = ?", (record_id,))
            stats["records"] = len(drop)
            entities = self._entities(conn)
            owners: dict[str, str] = {}
            for entity in entities:
                owners.setdefault(entity["name"].lower(), entity["name"])
            for entity in entities:
                for alias in entity["aliases"]:
                    owners.setdefault(str(alias).lower(), entity["name"])
            for entity in entities:
                cleaned: list[str] = []
                seen_alias: set[str] = set()
                changed = False
                for alias in entity["aliases"]:
                    text = str(alias)
                    low = text.lower()
                    if low in seen_alias or owners.get(low) != entity["name"]:
                        changed = True
                        continue
                    seen_alias.add(low)
                    cleaned.append(text)
                if changed:
                    stats["aliases"] += len(entity["aliases"]) - len(cleaned)
                    conn.execute(
                        "UPDATE entities SET aliases = ? WHERE name = ?",
                        (json.dumps(cleaned), entity["name"]),
                    )
        return stats

    # -- public write ------------------------------------------------------ #

    def add(self, entity: str, attribute: str, value: Any, *,
            unit: str | None = None, date: str | None = None,
            note: str | None = None, kind: str | None = None,
            alias: str | None = None) -> dict[str, Any]:
        """Save one dated record. Unmatched input returns the entity list."""
        phrase = _norm_phrase(entity)
        extra_alias = _norm_phrase(alias) if alias not in (None, "") else ""
        if not phrase:
            raise ValueError("entity is empty")
        attr = _norm_attr(attribute)
        if not attr:
            raise ValueError("attribute is empty")
        value_num, value_text = _split_value(value)
        day = _check_date(date)
        unit_text = str(unit).strip() if unit not in (None, "") else None
        unit_text = unit_text or None
        note_text = str(note).strip() if note not in (None, "") else None
        if note_text and len(note_text) > MAX_NOTE_CHARS:
            note_text = note_text[: MAX_NOTE_CHARS - 1].rstrip() + "…"
        note_text = note_text or None
        kind_text = None
        if kind not in (None, ""):
            kind_text = str(kind).strip().lower()
            if kind_text not in KINDS:
                raise ValueError(f"kind must be one of {', '.join(KINDS)}")

        with self._lock, self._db() as conn:
            entities = self._entities(conn)
            match = self._exact(entities, phrase)
            created = False
            alias_added = False
            alias_saved: str | None = None
            alias_conflict: str | None = None
            if match is None:
                prefix = phrase.split(".", 1)[0] if "." in phrase else ""
                create_kind = kind_text or (prefix if prefix in KINDS else None)
                if create_kind is None:
                    return {"status": "need_entity", "input": phrase,
                            "entities": self._ordered(entities, phrase)}
                slug = _slug(phrase)
                if not slug:
                    raise ValueError("entity name has no usable letters")
                if "." in slug and slug.split(".", 1)[0] in KINDS:
                    name = slug
                    create_kind = slug.split(".", 1)[0]
                else:
                    name = f"{create_kind}.{slug}"
                display = " ".join(str(entity).strip().split())
                aliases: list[str] = []
                for candidate in (phrase, extra_alias):
                    if (candidate and candidate != name.lower()
                            and candidate not in aliases):
                        aliases.append(candidate)
                conn.execute(
                    "INSERT INTO entities(name, kind, display, aliases, "
                    "created_at) VALUES (?, ?, ?, ?, ?)",
                    (name, create_kind, display, json.dumps(aliases), _now()),
                )
                match = {"name": name, "kind": create_kind, "display": display,
                         "aliases": aliases}
                created = True
            else:
                name = match["name"]
                known_aliases = list(match["aliases"])
                wanted: list[str] = []
                if phrase != name.lower():
                    wanted.append(phrase)
                if extra_alias and extra_alias != name.lower():
                    wanted.append(extra_alias)
                changed = False
                for candidate in wanted:
                    if candidate in known_aliases:
                        continue
                    owner = next(
                        (other["name"] for other in entities
                         if other["name"] != name
                         and (candidate == other["name"].lower()
                              or candidate in other["aliases"])),
                        None,
                    )
                    if owner is not None:
                        alias_conflict = owner
                        continue
                    if len(known_aliases) >= MAX_ALIASES:
                        continue
                    known_aliases.append(candidate)
                    alias_added = True
                    alias_saved = candidate
                    changed = True
                if changed:
                    conn.execute(
                        "UPDATE entities SET aliases = ? WHERE name = ?",
                        (json.dumps(known_aliases), name),
                    )
                    match["aliases"] = known_aliases

            prev_row = conn.execute(
                "SELECT * FROM records WHERE entity = ? AND attribute = ? "
                "AND date <= ? ORDER BY date DESC, id DESC LIMIT 1",
                (name, attr, day),
            ).fetchone()
            previous = _row(prev_row) if prev_row is not None else None

            cursor = conn.execute(
                "INSERT INTO records(entity, attribute, value_num, value_text, "
                "unit, date, note, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (name, attr, value_num, value_text, unit_text, day, note_text,
                 _now()),
            )
            record = {
                "id": cursor.lastrowid,
                "entity": name,
                "attribute": attr,
                "value_num": value_num,
                "value_text": value_text,
                "unit": unit_text,
                "date": day,
                "note": note_text,
            }
            change = None
            if (value_num is not None and previous is not None
                    and previous.get("value_num") is not None):
                change = round(value_num - previous["value_num"], 6)
            return {
                "status": "saved",
                "input": phrase,
                "entity": match,
                "created": created,
                "alias_added": alias_added,
                "alias_saved": alias_saved,
                "alias_conflict": alias_conflict,
                "record": record,
                "previous": previous,
                "change": change,
            }


__all__ = ["KINDS", "MAX_ENTITIES", "MAX_HISTORY", "RecordStore"]
