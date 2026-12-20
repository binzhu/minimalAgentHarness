"""Skill data storage: original files plus an append-only index.

Layout for one skill and one user:

    skills/<skill>/data/<user>/files/<hash>.tcx   original upload, unchanged
    skills/<skill>/data/<user>/<data_file>        one JSON record per line

The raw file keeps every value from the source; the index line keeps the
parsed fields so the agent can read a session without loading the whole
file. Saving the same activity id twice returns the existing record instead
of appending a duplicate.
"""

from __future__ import annotations

import hashlib
import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .registry import SKILLS_DIR, Skill, SkillError, load_skill

USER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_LOCKS: dict[str, threading.RLock] = {}
_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _activity_key(parsed: dict[str, Any]) -> tuple[str, str]:
    activities = parsed.get("activities") or []
    first = activities[0] if activities else {}
    return str(first.get("id") or ""), str(first.get("sport") or "")


class SkillStore:
    """Reads and writes one skill's data under `skills/<skill>/data/`."""

    def __init__(self, root: Path | str = SKILLS_DIR) -> None:
        self.root = Path(root)

    def skill(self, skill_id: str) -> Skill:
        return load_skill(skill_id, self.root)

    def records(self, skill_id: str, user_id: str) -> list[dict[str, Any]]:
        """Index records for one user, oldest first."""
        skill = self.skill(skill_id)
        path = skill.index_path(self._user(user_id))
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if isinstance(item, dict):
                out.append(item)
        return out

    def save(self, skill_id: str, user_id: str, raw: bytes,
             parsed: dict[str, Any], source_name: str = "") -> dict[str, Any]:
        """Save the original file and append one index record.

        Returns `{"status": "saved" | "exists", "record": ..., "path": ...}`.
        """
        skill = self.skill(skill_id)
        user = self._user(user_id)
        activities = parsed.get("activities") or []
        if not activities:
            raise SkillError("nothing to record: TCX has no activity")
        key, sport = _activity_key(parsed)
        digest = hashlib.sha256(raw).hexdigest()[:16]
        files_dir = skill.files_dir(user)
        index_path = skill.index_path(user)
        files_dir.mkdir(parents=True, exist_ok=True)

        lock = _lock_for(index_path)
        with lock:
            existing = self.records(skill_id, user)
            if key:
                for item in existing:
                    if item.get("activity_id") == key:
                        return {"status": "exists", "record": item,
                                "path": index_path}

            suffix = Path(source_name).suffix or ".tcx"
            saved = files_dir / f"{digest}{suffix.lower()}"
            if not saved.exists():
                saved.write_bytes(raw)

            record: dict[str, Any] = {
                "recorded_at": _now(),
                "skill": skill.id,
                "user": user,
                "source_name": source_name or saved.name,
                "raw_file": f"files/{saved.name}",
                "activity_id": key,
                "sport": sport,
                "activities": activities,
            }
            with index_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return {"status": "saved", "record": record, "path": index_path}

    @staticmethod
    def _user(user_id: str) -> str:
        value = str(user_id or "").strip()
        if not USER_ID.match(value):
            raise SkillError(f"invalid user id: {user_id!r}")
        return value


__all__ = ["SkillStore"]
