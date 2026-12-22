"""Thin agent-facing tool wrappers for Franky.

The tools call `TodoService` with the signed-in user's id; the model never
chooses permissions. The scope/list_type guidelines live in the tool
descriptions (config/tools.json) and in `resolve_scope_and_type`.

Reminder linking only stores an existing `reminder_id` on an item. The cron
schedule stays the single source of truth for when a reminder fires.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from miniagent.agent.tools import Tool, Toolbox, ToolError
from miniagent.config import DEFAULT_TOOLS_PATH, ConfigError, load_tool_schemas

from .models import TodoError
from .service import UNSET, TodoService, resolve_scope_and_type

TOOL_NAMES = (
    "todo_create_list",
    "todo_add_items",
    "todo_list_summary",
    "todo_update_item",
)


def _describe_item(item: dict[str, Any]) -> str:
    text = f"[{item['id']}] {item['title']} ({item['status']})"
    if item.get("notes"):
        text += f" — notes: {item['notes']}"
    if item.get("reminder_id"):
        text += f" — reminder: {item['reminder_id']}"
    return text


def bind_todo_tools(
    toolbox: Toolbox,
    service: TodoService,
    *,
    user_id: str,
    schemas_path: str | Path | None = None,
    allowed: frozenset[str] | None = None,
) -> None:
    """Register (or replace) the four todo tools for one user."""
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}

    def todo_create_list(
        title: str,
        list_type: str | None = None,
        scope: str | None = None,
        description: str | None = None,
        user_ids: list[str] | None = None,
    ) -> str:
        combined = f"{title or ''} {description or ''}".strip()
        try:
            chosen_type, chosen_scope, ambiguity = resolve_scope_and_type(
                combined, list_type=list_type, scope=scope
            )
            if chosen_scope is None:
                raise ToolError(
                    "Do not create the list yet. "
                    + (ambiguity or "the scope is not clear.")
                    + " Ask the user to confirm, then call todo_create_list "
                    "again with scope='personal' or scope='family'."
                )
            created = service.create_list(
                user_id,
                title=title,
                list_type=chosen_type,
                scope=chosen_scope,
                user_ids=user_ids,
            )
        except TodoError as exc:
            raise ToolError(str(exc)) from None
        users = ", ".join(created.get("user_ids") or [])
        return (
            f"Created todo list {created['id']} '{created['title']}' "
            f"(list_type={created['list_type']}, scope={created['scope']}, "
            f"users={users})."
        )

    def todo_add_items(
        list_id: str,
        items: list[Any] | None = None,
        title: str | None = None,
        notes: str | None = None,
        reminder_id: str | None = None,
    ) -> str:
        if not str(list_id or "").strip():
            raise ToolError("list_id is required")
        raw_items: list[Any]
        if items is not None:
            if not isinstance(items, list):
                raise ToolError("items must be a list of titles or objects")
            raw_items = list(items)
        elif title is not None:
            raw_items = [{"title": title, "notes": notes,
                          "reminder_id": reminder_id}]
        else:
            raise ToolError("give items or title")
        if not raw_items:
            raise ToolError("items is empty")
        added: list[str] = []
        try:
            for entry in raw_items:
                if isinstance(entry, str):
                    item = service.add_item(
                        user_id, str(list_id).strip(), title=entry
                    )
                elif isinstance(entry, dict):
                    item = service.add_item(
                        user_id,
                        str(list_id).strip(),
                        title=entry.get("title"),
                        notes=entry.get("notes"),
                        reminder_id=entry.get("reminder_id"),
                    )
                else:
                    raise ToolError(
                        "each item must be a title string or an object with "
                        "title, optional notes and reminder_id"
                    )
                added.append(_describe_item(item))
        except TodoError as exc:
            raise ToolError(str(exc)) from None
        lines = [f"Added {len(added)} item(s) to list {list_id}:"]
        lines.extend(f"- {line}" for line in added)
        return "\n".join(lines)

    def todo_list_summary(
        scope: str = "all",
        list_type: str | None = None,
        include_items: bool = False,
    ) -> str:
        try:
            lists = service.list_summaries(
                user_id, scope=scope, list_type=list_type
            )
            grouped = (
                service.open_items_by_lists(
                    user_id, [entry["id"] for entry in lists]
                )
                if include_items else {}
            )
        except TodoError as exc:
            raise ToolError(str(exc)) from None
        if not lists:
            return "No todo lists found."
        lines: list[str] = []
        for entry in lists:
            head = (
                f"- {entry['id']} | {entry['title']} | "
                f"type={entry['list_type']} scope={entry['scope']} | "
                f"open {entry['open_count']}/{entry['total_count']}"
            )
            lines.append(head)
            if include_items:
                for item in grouped.get(entry["id"], []):
                    lines.append("    " + _describe_item(item))
        return "\n".join(lines)

    def todo_update_item(
        item_id: str,
        status: str | None = UNSET,
        title: str | None = UNSET,
        notes: str | None = UNSET,
        position: int | None = UNSET,
        reminder_id: str | None = UNSET,
    ) -> str:
        if not str(item_id or "").strip():
            raise ToolError("item_id is required")
        try:
            updated = service.update_item(
                user_id,
                str(item_id).strip(),
                title=title,
                notes=notes,
                status=status,
                position=position,
                reminder_id=reminder_id,
            )
        except TodoError as exc:
            raise ToolError(str(exc)) from None
        return "Updated item: " + _describe_item(updated)

    functions = {
        "todo_create_list": todo_create_list,
        "todo_add_items": todo_add_items,
        "todo_list_summary": todo_list_summary,
        "todo_update_item": todo_update_item,
    }

    for name in TOOL_NAMES:
        if allowed is not None and name not in allowed:
            continue
        spec = specs.get(name)
        if spec is None:
            raise ConfigError(f"tool {name!r} is missing from {path}")
        tool = Tool(
            name=name,
            description=spec["description"],
            parameters=spec["parameters"],
            fn=functions[name],
        )
        if toolbox.get(name) is None:
            toolbox.register(tool)
        else:
            toolbox.replace(tool)


__all__ = ["TOOL_NAMES", "bind_todo_tools"]
