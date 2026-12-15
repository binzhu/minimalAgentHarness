"""The live schedule file: one atomic way to read, add, update and remove tasks.

`users/<user>/cron/task.json` has two writers now:

* `Cron` deletes a one-off task after it has been delivered,
* the email integration adds, updates or cancels reminder tasks when a new
  email arrives.

Both go through this module and its per-file lock, so an edit can never lose a
change made by the other side at the same moment. A read or write problem is a
`ScheduleError`; the caller decides whether to log it or retry. A file that
cannot be parsed is never overwritten, because silently replacing a broken
schedule with an empty one would drop every task in it.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

__all__ = [
    "ScheduleError",
    "load",
    "task_list",
    "add",
    "update",
    "remove",
    "tasks_for_thread",
    "find",
]


class ScheduleError(RuntimeError):
    """The schedule file could not be read, parsed or written."""


_locks: dict[str, threading.RLock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.RLock()
        return lock


def _read(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"tasks": []}
    except (OSError, ValueError) as exc:
        raise ScheduleError(f"cannot read {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ScheduleError(f"{path} must contain a JSON object")
    tasks = payload.get("tasks", [])
    if not isinstance(tasks, list):
        raise ScheduleError(f'{path} needs a "tasks" list')
    payload["tasks"] = [task for task in tasks if isinstance(task, dict)]
    return payload


def _write(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        os.replace(temp, path)
    except OSError as exc:
        raise ScheduleError(f"cannot write {path}: {exc}") from exc


def load(path: Path | str) -> dict[str, Any]:
    """The whole file, with a `tasks` list. A missing file is an empty one."""
    target = Path(path)
    with _lock_for(target):
        return _read(target)


def task_list(path: Path | str) -> list[dict[str, Any]]:
    return [dict(task) for task in load(path)["tasks"]]


def find(path: Path | str, task_id: str) -> dict[str, Any] | None:
    for task in task_list(path):
        if str(task.get("id") or "") == task_id:
            return task
    return None


def add(path: Path | str, task: dict[str, Any]) -> dict[str, Any]:
    """Append one task. A duplicate id is an error, not a silent replacement."""
    task_id = str(task.get("id") or "").strip()
    if not task_id:
        raise ScheduleError("a task needs an id")
    target = Path(path)
    with _lock_for(target):
        payload = _read(target)
        if any(str(existing.get("id") or "") == task_id
               for existing in payload["tasks"]):
            raise ScheduleError(f"task {task_id!r} already exists")
        payload["tasks"].append(dict(task))
        _write(target, payload)
    return dict(task)


def update(path: Path | str, task_id: str,
           patch: dict[str, Any]) -> dict[str, Any] | None:
    """Merge `patch` into one task. `None` when no task has that id."""
    target = Path(path)
    with _lock_for(target):
        payload = _read(target)
        for index, existing in enumerate(payload["tasks"]):
            if str(existing.get("id") or "") == task_id:
                merged = {**existing, **patch}
                payload["tasks"][index] = merged
                _write(target, payload)
                return dict(merged)
    return None


def remove(path: Path | str, task_id: str) -> bool:
    """Delete one task. `True` when a task was removed."""
    target = Path(path)
    with _lock_for(target):
        payload = _read(target)
        kept = [task for task in payload["tasks"]
                if str(task.get("id") or "") != task_id]
        if len(kept) == len(payload["tasks"]):
            return False
        payload["tasks"] = kept
        _write(target, payload)
        return True


def tasks_for_thread(path: Path | str, thread_id: str,
                     user: str | None = None) -> list[dict[str, Any]]:
    """Every email-created task that came from this mail thread.

    With `user`, only that user's tasks are returned, so one mailbox's thread
    list never exposes another user's reminders.
    """
    if not thread_id:
        return []
    found: list[dict[str, Any]] = []
    for task in task_list(path):
        if user is not None and str(task.get("user") or "") != str(user):
            continue
        source = task.get("source")
        if (isinstance(source, dict) and source.get("type") == "email"
                and str(source.get("thread_id") or "") == thread_id):
            found.append(task)
    return found
