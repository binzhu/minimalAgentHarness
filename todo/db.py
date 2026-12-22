"""SQLite handle and schema for the todo feature.

The database lives at `todo/todos.db` by default. WAL is set once on the file
and foreign keys are turned on for every connection. Schema setup is
versioned with `PRAGMA user_version`, so a later migration is one entry in
`MIGRATIONS`.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .models import TodoError

# Default database path: <project root>/todo/todos.db.
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "todos.db"

_LOCKS: dict[str, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _migrate_v1(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS todo_lists (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            list_type TEXT NOT NULL DEFAULT 'todo',
            scope TEXT NOT NULL DEFAULT 'personal',
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived_at TEXT
        );

        CREATE TABLE IF NOT EXISTS todo_list_access (
            list_id TEXT NOT NULL REFERENCES todo_lists(id) ON DELETE CASCADE,
            user_id TEXT NOT NULL,
            added_at TEXT NOT NULL,
            PRIMARY KEY (list_id, user_id)
        );

        CREATE TABLE IF NOT EXISTS todo_items (
            id TEXT PRIMARY KEY,
            list_id TEXT NOT NULL REFERENCES todo_lists(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'open',
            position INTEGER NOT NULL DEFAULT 0,
            reminder_id TEXT,
            created_by TEXT NOT NULL,
            completed_by TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            completed_at TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_access_user
            ON todo_list_access(user_id, list_id);
        CREATE INDEX IF NOT EXISTS idx_lists_active
            ON todo_lists(archived_at, updated_at DESC);
        CREATE INDEX IF NOT EXISTS idx_items_list_pos
            ON todo_items(list_id, status, position);
        CREATE INDEX IF NOT EXISTS idx_items_reminder
            ON todo_items(reminder_id);
        """
    )


# One entry per schema version, applied in order when user_version is behind.
MIGRATIONS = (_migrate_v1,)


class TodoDB:
    """One SQLite file, its lock and its schema version."""

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else DEFAULT_DB_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _lock_for(self.path)
        self._init()

    def _init(self) -> None:
        with self._lock:
            conn = sqlite3.connect(self.path, timeout=5.0)
            try:
                # WAL is persistent on the file; set it during setup.
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA foreign_keys = ON")
                version = conn.execute("PRAGMA user_version").fetchone()[0]
                target = len(MIGRATIONS)
                if version > target:
                    raise TodoError(
                        f"todo database {self.path} is version {version}, "
                        f"newer than this code ({target})"
                    )
                for index in range(version, target):
                    MIGRATIONS[index](conn)
                    conn.execute(f"PRAGMA user_version = {index + 1}")
                conn.commit()
            finally:
                conn.close()

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """A connection with foreign keys on and a commit/rollback around it."""
        conn = sqlite3.connect(self.path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A connection under the per-file write lock."""
        with self.lock, self.connect() as conn:
            yield conn
