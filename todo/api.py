"""REST API dispatch for the todo widget.

The HTTP handler calls `TodoApi.handle(user_id, method, path, query, body)`
after it has authenticated the caller. This module knows nothing about
cookies or sockets: it returns `(status, payload)`.

Routes:

    GET    /api/todo/lists?scope=all|personal|family&type=<list_type>
    POST   /api/todo/lists
    PATCH  /api/todo/lists/<list_id>
    GET    /api/todo/lists/<list_id>/items
    POST   /api/todo/lists/<list_id>/items
    PATCH  /api/todo/items/<item_id>
    DELETE /api/todo/items/<item_id>
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import unquote

from .models import TodoError, TodoForbidden, TodoNotFound
from .service import UNSET, TodoService

PREFIX = "/api/todo/"


def _first(query: Any, key: str) -> str | None:
    if not query:
        return None
    value = query.get(key)
    if isinstance(value, (list, tuple)):
        return str(value[0]) if value else None
    if value is None:
        return None
    return str(value)


class TodoApi:
    """Route requests to one `TodoService`."""

    def __init__(
        self,
        service: TodoService | None = None,
        *,
        db_path: Path | str | None = None,
    ) -> None:
        self.service = service or TodoService(db_path)

    def handle(
        self,
        user_id: str,
        method: str,
        path: str,
        query: Any = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        verb = str(method or "").upper()
        clean = unquote(str(path or ""))
        parts = [part for part in clean.split("/") if part]
        data = body if isinstance(body, dict) else {}
        try:
            # /api/todo/lists...
            if len(parts) >= 3 and parts[0] == "api" and parts[1] == "todo":
                rest = parts[2:]
                if rest == ["lists"] and verb == "GET":
                    scope = _first(query, "scope") or "all"
                    list_type = _first(query, "type")
                    lists = self.service.list_summaries(
                        user_id, scope=scope, list_type=list_type
                    )
                    return 200, {"ok": True, "lists": lists}
                if rest == ["lists"] and verb == "POST":
                    created = self.service.create_list(
                        user_id,
                        title=data.get("title"),
                        list_type=data.get("list_type"),
                        scope=data.get("scope"),
                        user_ids=data.get("user_ids"),
                    )
                    return 201, {"ok": True, "list": created,
                                 "user_ids": created.get("user_ids", [])}
                if len(rest) == 2 and rest[0] == "lists" and verb == "PATCH":
                    changes = self._list_changes(data)
                    updated = self.service.update_list(
                        user_id, rest[1], **changes
                    )
                    return 200, {"ok": True, "list": updated,
                                 "user_ids": updated.get("user_ids", [])}
                if (len(rest) == 3 and rest[0] == "lists"
                        and rest[2] == "items"):
                    list_id = rest[1]
                    if verb == "GET":
                        items = self.service.list_items(user_id, list_id)
                        return 200, {"ok": True, "list_id": list_id,
                                     "items": items}
                    if verb == "POST":
                        item = self.service.add_item(
                            user_id,
                            list_id,
                            title=data.get("title"),
                            notes=data.get("notes"),
                            reminder_id=data.get("reminder_id"),
                        )
                        return 201, {"ok": True, "item": item}
                if len(rest) == 2 and rest[0] == "items":
                    item_id = rest[1]
                    if verb == "PATCH":
                        changes = self._item_changes(data)
                        item = self.service.update_item(
                            user_id, item_id, **changes
                        )
                        return 200, {"ok": True, "item": item}
                    if verb == "DELETE":
                        removed = self.service.delete_item(user_id, item_id)
                        return 200, removed
            return 404, {"error": "not_found", "path": clean}
        except TodoForbidden as exc:
            return 403, {"error": "forbidden", "message": str(exc)}
        except TodoNotFound as exc:
            return 404, {"error": "not_found", "message": str(exc)}
        except TodoError as exc:
            return 400, {"error": "bad_request", "message": str(exc)}

    @staticmethod
    def _list_changes(data: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        if "title" in data:
            changes["title"] = data.get("title")
        if "list_type" in data:
            changes["list_type"] = data.get("list_type")
        if "scope" in data:
            changes["scope"] = data.get("scope")
        if "archived" in data:
            changes["archived"] = data.get("archived")
        if "user_ids" in data:
            changes["user_ids"] = data.get("user_ids")
        return changes

    @staticmethod
    def _item_changes(data: dict[str, Any]) -> dict[str, Any]:
        changes: dict[str, Any] = {}
        for key in ("title", "notes", "status", "position", "reminder_id"):
            if key in data:
                changes[key] = data.get(key)
        return changes

    def handle_json(self, user_id: str, method: str, path: str,
                    query: Any = None,
                    body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        """Alias kept for callers that prefer the explicit name."""
        return self.handle(user_id, method, path, query, body)


__all__ = ["PREFIX", "TodoApi", "UNSET"]
