"""Build and save one chat reminder task in a user's cron schedule."""

from __future__ import annotations

import re
import uuid
from datetime import date as date_cls, datetime
from pathlib import Path
from typing import Any

from .. import schedule

_WEEKDAYS = {
    "mon": "mon", "monday": "mon",
    "tue": "tue", "tues": "tue", "tuesday": "tue",
    "wed": "wed", "weds": "wed", "wednesday": "wed",
    "thu": "thu", "thur": "thu", "thurs": "thu", "thursday": "thu",
    "fri": "fri", "friday": "fri",
    "sat": "sat", "saturday": "sat",
    "sun": "sun", "sunday": "sun",
}


class ReminderError(ValueError):
    """A reminder request the model should fix and retry."""


def _time_text(value: object, default: str) -> str:
    raw = str(value or "").strip() or default
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", raw):
        raise ReminderError("at must be HH:MM in 24-hour local time")
    return raw


def _day_names(value: object) -> list[str]:
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    names: list[str] = []
    for item in items:
        key = str(item).strip().lower()
        name = _WEEKDAYS.get(key)
        if name is None:
            raise ReminderError(
                f"unknown weekday {item!r}; use mon, tue, wed, thu, fri, sat, sun "
                "or the full names")
        if name not in names:
            names.append(name)
    if not names:
        raise ReminderError("days must contain at least one weekday")
    return names


def create_reminder(schedule_path: Path | str, *, user_id: str, chat_id: str,
                    message: str, at: str | None = None,
                    date: str | None = None, days: object = None,
                    push: bool = True, default_time: str = "09:00",
                    now: datetime | None = None) -> dict[str, Any]:
    """Validate one reminder request and add its task to `task.json`."""
    text = str(message or "").strip()
    if not text:
        raise ReminderError("message is required")
    time_text = _time_text(at, default_time)
    day_names = _day_names(days)
    date_text = str(date).strip() if date else None
    if date_text and day_names:
        raise ReminderError("use date for a one-off reminder or days for a "
                            "recurring reminder, not both")
    if not date_text and not day_names:
        raise ReminderError("give date (YYYY-MM-DD) for a one-off reminder or "
                            "days for a recurring reminder")

    when: dict[str, Any] = {"at": time_text}
    task: dict[str, Any] = {
        "id": f"chat-{uuid.uuid4().hex[:8]}",
        "user": str(user_id),
        "action": f"Send the user this reminder: {text}",
        "push": bool(push),
        "source": {"type": "chat", "chat_id": str(chat_id)},
    }
    if date_text:
        try:
            due = date_cls.fromisoformat(date_text)
        except ValueError:
            raise ReminderError("date must be YYYY-MM-DD") from None
        hour, minute = (int(part) for part in time_text.split(":"))
        moment = datetime(due.year, due.month, due.day, hour, minute)
        current = now or datetime.now()
        if moment <= current:
            raise ReminderError(
                f"{due.isoformat()} {time_text} is in the past; choose a "
                "future date and time")
        when["date"] = due.isoformat()
        task["once"] = True
    elif len(day_names) == 1:
        when["day"] = day_names[0]
    else:
        when["days"] = day_names
    task["when"] = when

    try:
        return schedule.add(schedule_path, task)
    except schedule.ScheduleError as exc:
        raise ReminderError(str(exc)) from None
