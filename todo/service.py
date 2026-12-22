"""Todo service: CRUD, access checks, scope resolution and batched reads.

The service takes a `user_id` from the caller on every method. It never
trusts a user id sent in a request body: the API and the agent tools pass the
signed-in user. Every read and write checks

    EXISTS (SELECT 1 FROM todo_list_access WHERE list_id = ? AND user_id = ?)

before touching a list or its items.

`todo_list_access` is an access control list only. It says who may view and
edit a list; it does not assign items to people.
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

from .db import TodoDB
from .models import (
    ItemStatus,
    ListType,
    Scope,
    TodoError,
    TodoForbidden,
    TodoNotFound,
    parse_list_type,
    parse_notes,
    parse_position,
    parse_reminder_id,
    parse_scope,
    parse_status,
    parse_title,
    parse_user_ids,
)

UNSET = object()

# -- scope resolution heuristics ------------------------------------------- #

_FAMILY_WORDS = re.compile(
    r"\b(family|shared|our|ours|household|everyone|kids|children|"
    r"trip|vacation|holiday)\b",
    re.IGNORECASE,
)
_PERSONAL_WORDS = re.compile(
    r"\b(personal|private|myself|my\s+own|for\s+me|my)\b",
    re.IGNORECASE,
)
_SHOPPING_WORDS = re.compile(
    r"\b(shopping|shop|groceries|grocery|supermarket|buy|purchase|"
    r"supplies|errands?)\b",
    re.IGNORECASE,
)
_TRAVEL_WORDS = re.compile(
    r"\b(travel|trip|vacation|holiday|flight|flights|packing|pack|"
    r"itinerary|journey)\b",
    re.IGNORECASE,
)
_PROJECT_WORDS = re.compile(
    r"\b(project|build|sprint|backlog|milestone|bug|feature|"
    r"side\s+project|pc\s+build|pc\s+parts?)\b",
    re.IGNORECASE,
)
_HOUSEHOLD_WORDS = re.compile(
    r"\b(household|home|chores?|cleaning|repairs?|supplies|shopping|"
    r"groceries)\b",
    re.IGNORECASE,
)
_PERSONAL_HINTS = re.compile(
    r"\b(pc\s+build|pc\s+parts?|parts?\s+for|my\s+project|"
    r"personal|private|myself)\b",
    re.IGNORECASE,
)


def infer_list_type(text: str) -> ListType:
    """Pick a purpose from free text; default to `todo`."""
    value = str(text or "")
    if _TRAVEL_WORDS.search(value):
        return ListType.travel
    if _SHOPPING_WORDS.search(value):
        return ListType.shopping
    if _PROJECT_WORDS.search(value):
        return ListType.project
    return ListType.todo


def resolve_scope_and_type(
    text: str,
    *,
    list_type: str | ListType | None = None,
    scope: str | Scope | None = None,
) -> tuple[str, str, str | None]:
    """Decide `list_type` and `scope` from meaning and explicit values.

    Returns `(list_type, scope, ambiguity)`. When `scope` is `None`, the scope
    is not clear and `ambiguity` explains why: the caller (Franky) must ask
    the user to confirm before creating the list.

    Rules, in order:
    * an explicit value always wins;
    * explicit user words win (`family`/`shared` -> family, `my`/`personal`
      -> personal);
    * shopping and travel lists default to family;
    * project lists and personal purchases default to personal;
    * generic todo/other lists with a household word go to family, and with
      a personal hint go to personal;
    * anything else is ambiguous.
    """
    value = str(text or "")
    lower = value.lower()

    if list_type is not None:
        chosen_type = parse_list_type(list_type)
    else:
        chosen_type = infer_list_type(lower)

    if scope is not None and str(scope).strip() != "":
        return chosen_type.value, parse_scope(scope).value, None

    if _FAMILY_WORDS.search(lower):
        return chosen_type.value, Scope.family.value, None
    if _PERSONAL_WORDS.search(lower):
        return chosen_type.value, Scope.personal.value, None

    if chosen_type in (ListType.shopping, ListType.travel):
        return chosen_type.value, Scope.family.value, None
    if chosen_type is ListType.project:
        return chosen_type.value, Scope.personal.value, None

    if _HOUSEHOLD_WORDS.search(lower):
        return chosen_type.value, Scope.family.value, None
    if _PERSONAL_HINTS.search(lower):
        return chosen_type.value, Scope.personal.value, None

    return (
        chosen_type.value,
        None,
        "the scope is not clear from the title; ask the user whether this "
        "list is personal or shared with the family before creating it",
    )


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


class TodoService:
    """All todo operations for one database file."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        family_users: Callable[[], Iterable[str]] | None = None,
    ) -> None:
        self.db = TodoDB(db_path)
        self._family_users = family_users
        self.path = self.db.path

    # -- scope helpers ----------------------------------------------------- #

    def family_user_ids(self) -> list[str]:
        """User ids that count as the family for a family-scoped list."""
        if self._family_users is None:
            return []
        try:
            values = self._family_users()
        except Exception:  # noqa: BLE001 - a bad provider must not break lists
            return []
        ids: list[str] = []
        for item in values or ():
            user_id = str(item or "").strip().lower()
            if user_id and user_id not in ids:
                ids.append(user_id)
        return ids

    def default_access_users(self, scope: str | Scope, user_id: str) -> list[str]:
        """Default access list: `[current_user]` or every family user."""
        current = str(user_id).strip()
        chosen = parse_scope(scope)
        if chosen is Scope.personal:
            return [current]
        members = self.family_user_ids()
        if not members:
            members = [current]
        ordered: list[str] = []
        for member in [current, *members]:
            if member and member not in ordered:
                ordered.append(member)
        return ordered

    # -- access helpers ---------------------------------------------------- #

    @staticmethod
    def _has_access(conn: sqlite3.Connection, list_id: str, user_id: str) -> bool:
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM todo_list_access "
            "WHERE list_id = ? AND user_id = ?)",
            (list_id, user_id),
        ).fetchone()
        return bool(row[0])

    def _require_list(
        self, conn: sqlite3.Connection, list_id: str, user_id: str
    ) -> dict[str, Any]:
        exists = conn.execute(
            "SELECT 1 FROM todo_lists WHERE id = ?", (list_id,)
        ).fetchone()
        if exists is None:
            raise TodoNotFound(f"todo list {list_id!r} not found")
        if not self._has_access(conn, list_id, user_id):
            raise TodoForbidden("you do not have access to this todo list")
        row = conn.execute(
            "SELECT * FROM todo_lists WHERE id = ?", (list_id,)
        ).fetchone()
        return dict(row)

    def _require_item(
        self, conn: sqlite3.Connection, item_id: str, user_id: str
    ) -> dict[str, Any]:
        item = conn.execute(
            "SELECT * FROM todo_items WHERE id = ?", (item_id,)
        ).fetchone()
        if item is None:
            raise TodoNotFound(f"todo item {item_id!r} not found")
        self._require_list(conn, item["list_id"], user_id)
        return dict(item)

    @staticmethod
    def _touch_list(conn: sqlite3.Connection, list_id: str, now: str) -> None:
        conn.execute(
            "UPDATE todo_lists SET updated_at = ? WHERE id = ?", (now, list_id)
        )

    @staticmethod
    def _access_users(conn: sqlite3.Connection, list_id: str) -> list[str]:
        rows = conn.execute(
            "SELECT user_id FROM todo_list_access WHERE list_id = ? "
            "ORDER BY added_at ASC, user_id ASC",
            (list_id,),
        ).fetchall()
        return [str(row["user_id"]) for row in rows]

    @staticmethod
    def _list_payload(
        conn: sqlite3.Connection, list_id: str, *, include_access: bool = False
    ) -> dict[str, Any]:
        row = conn.execute(
            "SELECT * FROM todo_lists WHERE id = ?", (list_id,)
        ).fetchone()
        payload = dict(row)
        if include_access:
            payload["user_ids"] = TodoService._access_users(conn, list_id)
        return payload

    # -- lists ------------------------------------------------------------- #

    def list_summaries(
        self,
        user_id: str,
        *,
        scope: str | None = "all",
        list_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Active lists visible to the user, with open/total counts.

        One grouped query, not one query per list.
        """
        scope_filter = (scope or "all").strip().lower()
        if scope_filter not in ("all", "personal", "family"):
            raise TodoError("scope must be all, personal or family")
        type_filter: str | None = None
        if list_type is not None and str(list_type).strip():
            type_filter = parse_list_type(list_type).value

        clauses = [
            "l.archived_at IS NULL",
            "EXISTS (SELECT 1 FROM todo_list_access a "
            "WHERE a.list_id = l.id AND a.user_id = ?)",
        ]
        params: list[Any] = [user_id]
        if scope_filter != "all":
            clauses.append("l.scope = ?")
            params.append(scope_filter)
        if type_filter is not None:
            clauses.append("l.list_type = ?")
            params.append(type_filter)

        sql = (
            "SELECT l.id, l.title, l.list_type, l.scope, l.created_by, "
            "l.created_at, l.updated_at, l.archived_at, "
            "COUNT(i.id) AS total_count, "
            "COALESCE(SUM(CASE WHEN i.status = 'open' THEN 1 ELSE 0 END), 0) "
            "AS open_count "
            "FROM todo_lists l "
            "LEFT JOIN todo_items i ON i.list_id = l.id "
            "WHERE " + " AND ".join(clauses) + " "
            "GROUP BY l.id "
            "ORDER BY l.updated_at DESC, l.created_at DESC"
        )
        with self.db.connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["total_count"] = int(item.get("total_count") or 0)
            item["open_count"] = int(item.get("open_count") or 0)
            summaries.append(item)
        return summaries

    def create_list(
        self,
        user_id: str,
        *,
        title: Any,
        list_type: Any = None,
        scope: Any = None,
        user_ids: Any = None,
    ) -> dict[str, Any]:
        clean_title = parse_title(title)
        clean_type = parse_list_type(list_type).value
        clean_scope = parse_scope(scope).value
        requested = parse_user_ids(user_ids)
        if requested is None:
            access_users = self.default_access_users(clean_scope, user_id)
        else:
            access_users = []
            for member in [str(user_id).strip(), *requested]:
                if member and member not in access_users:
                    access_users.append(member)
        if not access_users:
            access_users = [str(user_id).strip()]

        list_id = _new_id("list")
        now = _now()
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO todo_lists(id, title, list_type, scope, "
                "created_by, created_at, updated_at, archived_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                (list_id, clean_title, clean_type, clean_scope, user_id,
                 now, now),
            )
            for member in access_users:
                conn.execute(
                    "INSERT INTO todo_list_access(list_id, user_id, added_at) "
                    "VALUES (?, ?, ?)",
                    (list_id, member, now),
                )
            payload = self._list_payload(conn, list_id, include_access=True)
        payload["open_count"] = 0
        payload["total_count"] = 0
        return payload

    def update_list(
        self,
        user_id: str,
        list_id: str,
        *,
        title: Any = UNSET,
        list_type: Any = UNSET,
        scope: Any = UNSET,
        archived: Any = UNSET,
        user_ids: Any = UNSET,
    ) -> dict[str, Any]:
        now = _now()
        with self.db.transaction() as conn:
            current = self._require_list(conn, list_id, user_id)
            updates: list[str] = []
            params: list[Any] = []

            if title is not UNSET:
                updates.append("title = ?")
                params.append(parse_title(title))
            if list_type is not UNSET:
                updates.append("list_type = ?")
                params.append(parse_list_type(list_type).value)
            if scope is not UNSET:
                updates.append("scope = ?")
                params.append(parse_scope(scope).value)
            if archived is not UNSET:
                if archived is None:
                    archived_value = False
                elif isinstance(archived, bool):
                    archived_value = archived
                else:
                    raise TodoError("archived must be true or false")
                if archived_value:
                    updates.append("archived_at = ?")
                    params.append(current["archived_at"] or now)
                else:
                    updates.append("archived_at = NULL")

            if updates:
                updates.append("updated_at = ?")
                params.append(now)
                params.append(list_id)
                conn.execute(
                    "UPDATE todo_lists SET " + ", ".join(updates)
                    + " WHERE id = ?",
                    params,
                )

            if user_ids is not UNSET:
                cleaned = parse_user_ids(user_ids)
                if cleaned is None:
                    cleaned = []
                # The acting user always stays on the list, so an edit cannot
                # lock the editor out of it.
                members: list[str] = []
                for member in [str(user_id).strip(), *cleaned]:
                    if member and member not in members:
                        members.append(member)
                conn.execute(
                    "DELETE FROM todo_list_access WHERE list_id = ?", (list_id,)
                )
                for member in members:
                    conn.execute(
                        "INSERT INTO todo_list_access(list_id, user_id, added_at) "
                        "VALUES (?, ?, ?)",
                        (list_id, member, now),
                    )
                self._touch_list(conn, list_id, now)

            payload = self._list_payload(conn, list_id, include_access=True)
            counts = conn.execute(
                "SELECT COUNT(*) AS total_count, "
                "COALESCE(SUM(CASE WHEN status = 'open' THEN 1 ELSE 0 END), 0) "
                "AS open_count FROM todo_items WHERE list_id = ?",
                (list_id,),
            ).fetchone()
            payload["total_count"] = int(counts["total_count"] or 0)
            payload["open_count"] = int(counts["open_count"] or 0)
        return payload

    # -- items ------------------------------------------------------------- #

    def list_items(self, user_id: str, list_id: str) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            self._require_list(conn, list_id, user_id)
            rows = conn.execute(
                "SELECT * FROM todo_items WHERE list_id = ? "
                "ORDER BY (status = 'done') ASC, position ASC, created_at ASC",
                (list_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def add_item(
        self,
        user_id: str,
        list_id: str,
        *,
        title: Any,
        notes: Any = None,
        reminder_id: Any = None,
    ) -> dict[str, Any]:
        clean_title = parse_title(title)
        clean_notes = parse_notes(notes)
        clean_reminder = parse_reminder_id(reminder_id)
        now = _now()
        with self.db.transaction() as conn:
            self._require_list(conn, list_id, user_id)
            next_pos = conn.execute(
                "SELECT COALESCE(MAX(position) + 1, 0) FROM todo_items "
                "WHERE list_id = ?",
                (list_id,),
            ).fetchone()[0]
            item_id = _new_id("item")
            conn.execute(
                "INSERT INTO todo_items(id, list_id, title, notes, status, "
                "position, reminder_id, created_by, completed_by, created_at, "
                "updated_at, completed_at) "
                "VALUES (?, ?, ?, ?, 'open', ?, ?, ?, NULL, ?, ?, NULL)",
                (item_id, list_id, clean_title, clean_notes, int(next_pos),
                 clean_reminder, user_id, now, now),
            )
            self._touch_list(conn, list_id, now)
            row = conn.execute(
                "SELECT * FROM todo_items WHERE id = ?", (item_id,)
            ).fetchone()
        return dict(row)

    def update_item(
        self,
        user_id: str,
        item_id: str,
        *,
        title: Any = UNSET,
        notes: Any = UNSET,
        status: Any = UNSET,
        position: Any = UNSET,
        reminder_id: Any = UNSET,
    ) -> dict[str, Any]:
        now = _now()
        with self.db.transaction() as conn:
            current = self._require_item(conn, item_id, user_id)
            updates: list[str] = []
            params: list[Any] = []

            if title is not UNSET:
                updates.append("title = ?")
                params.append(parse_title(title))
            if notes is not UNSET:
                updates.append("notes = ?")
                params.append(parse_notes(notes))
            if position is not UNSET:
                updates.append("position = ?")
                params.append(parse_position(position))
            if reminder_id is not UNSET:
                updates.append("reminder_id = ?")
                params.append(parse_reminder_id(reminder_id))
            if status is not UNSET:
                new_status = parse_status(status).value
                updates.append("status = ?")
                params.append(new_status)
                if new_status == ItemStatus.done.value:
                    if current["status"] != ItemStatus.done.value:
                        updates.append("completed_at = ?")
                        params.append(now)
                        updates.append("completed_by = ?")
                        params.append(user_id)
                else:
                    updates.append("completed_at = NULL")
                    updates.append("completed_by = NULL")

            updates.append("updated_at = ?")
            params.append(now)
            params.append(item_id)
            conn.execute(
                "UPDATE todo_items SET " + ", ".join(updates)
                + " WHERE id = ?",
                params,
            )
            self._touch_list(conn, current["list_id"], now)
            row = conn.execute(
                "SELECT * FROM todo_items WHERE id = ?", (item_id,)
            ).fetchone()
        return dict(row)

    def delete_item(self, user_id: str, item_id: str) -> dict[str, Any]:
        now = _now()
        with self.db.transaction() as conn:
            current = self._require_item(conn, item_id, user_id)
            conn.execute("DELETE FROM todo_items WHERE id = ?", (item_id,))
            self._touch_list(conn, current["list_id"], now)
        return {"ok": True, "id": item_id, "list_id": current["list_id"]}

    # -- batched reads ----------------------------------------------------- #

    def open_items_by_lists(
        self, user_id: str, list_ids: Iterable[str]
    ) -> dict[str, list[dict[str, Any]]]:
        """Open items for many accessible lists in one query, grouped in Python.

        The order matches the contract: `list_id`, then `position ASC`,
        `created_at ASC`. Lists the user cannot access are skipped.
        """
        wanted = [str(list_id) for list_id in list_ids if str(list_id)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        with self.db.connect() as conn:
            rows = conn.execute(
                f"SELECT list_id FROM todo_list_access "
                f"WHERE user_id = ? AND list_id IN ({placeholders})",
                [user_id, *wanted],
            ).fetchall()
            allowed = {str(row["list_id"]) for row in rows}
            allowed_ids = [list_id for list_id in wanted if list_id in allowed]
            if not allowed_ids:
                return {}
            marks = ",".join("?" for _ in allowed_ids)
            items = conn.execute(
                f"SELECT * FROM todo_items "
                f"WHERE list_id IN ({marks}) AND status = 'open' "
                f"ORDER BY list_id, position ASC, created_at ASC",
                allowed_ids,
            ).fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {
            list_id: [] for list_id in allowed_ids
        }
        for row in items:
            item = dict(row)
            grouped.setdefault(item["list_id"], []).append(item)
        return grouped
