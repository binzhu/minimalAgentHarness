"""Bind the `schedule_reminder` tool to one user's cron schedule."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import (
    DEFAULT_TOOLS_PATH,
    ConfigError,
    RemindersSettings,
    load_tool_schemas,
)
from .create import ReminderError, create_reminder

_DAY_LABELS = {
    "mon": "Mon", "tue": "Tue", "wed": "Wed", "thu": "Thu",
    "fri": "Fri", "sat": "Sat", "sun": "Sun",
}


def _describe(task: dict[str, Any]) -> str:
    when = task["when"]
    if when.get("date"):
        timing = f"once on {when['date']} at {when['at']}"
    else:
        days = when.get("days") or [when["day"]]
        labels = ", ".join(_DAY_LABELS.get(day, day) for day in days)
        timing = f"every {labels} at {when['at']}"
    return f"Scheduled reminder {task['id']}: {timing}."


def bind_reminder_tool(toolbox: Toolbox, schedule_path: Path | str, *,
                       user_id: str, chat_id: str,
                       settings: RemindersSettings,
                       schemas_path: str | Path | None = None) -> None:
    """Register (or replace) `schedule_reminder` for this chat."""
    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}

    def schedule_reminder(message: str, at: str | None = None,
                          date: str | None = None,
                          days: list[str] | str | None = None,
                          push: bool | None = None) -> str:
        try:
            task = create_reminder(
                schedule_path,
                user_id=user_id,
                chat_id=chat_id,
                message=message,
                at=at,
                date=date,
                days=days,
                push=settings.push if push is None else push,
                default_time=settings.default_time,
            )
        except ReminderError as exc:
            raise ToolError(str(exc)) from None
        return _describe(task)

    spec = specs.get("schedule_reminder")
    if spec is None:
        raise ConfigError(f"tool 'schedule_reminder' is missing from {path}")
    tool = Tool(
        name="schedule_reminder",
        description=spec["description"],
        parameters=spec["parameters"],
        fn=schedule_reminder,
    )
    if toolbox.get("schedule_reminder") is None:
        toolbox.register(tool)
    else:
        toolbox.replace(tool)


__all__ = ["bind_reminder_tool"]
