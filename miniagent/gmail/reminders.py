"""Reminder dates and schedule edits for triaged email.

The rules live here in Python so the model cannot invent a date in the past:

* a normal due date reminds 2 days before, a birthday 7 days before, and the
  triager may ask for up to 15 days before for something far away,
* an event reminder is a chat message only (`push: false`),
* a deadline and a birthday also ring the phone,
* a due date already past is overdue, never a task scheduled in the past,
* reminders fire at 09:00 local time, as one-off (`once: true`) cron tasks,
* only tasks this feature created (source type `email`, same thread) can be
  updated or cancelled, so a triaged email can never delete a normal task.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .. import schedule

DEFAULT_LEAD_DAYS = 2
BIRTHDAY_LEAD_DAYS = 7
MAX_LEAD_DAYS = 15
REMINDER_AT = "09:00"

_SAFE = re.compile(r"[^A-Za-z0-9_-]+")


def clamp_lead(kind: str, lead_days: int | None) -> int:
    if lead_days is None:
        return BIRTHDAY_LEAD_DAYS if kind == "birthday" else DEFAULT_LEAD_DAYS
    return max(0, min(MAX_LEAD_DAYS, int(lead_days)))


def reminder_date(due: date, kind: str, lead_days: int | None,
                  today: date) -> date | None:
    """The day the reminder should fire, or `None` when `due` is already past."""
    if due < today:
        return None
    remind_on = due - timedelta(days=clamp_lead(kind, lead_days))
    return max(remind_on, today)


def task_id_for(message_id: str) -> str:
    safe = _SAFE.sub("-", str(message_id)).strip("-") or "mail"
    return f"email-{safe[:64]}"


def push_for(kind: str) -> bool:
    """Event reminders are chat messages only; deadlines and birthdays ring."""
    return kind != "event"


def build_task(*, task_id: str, user: str, email: Any, due: date,
               kind: str, action_required: bool, lead_days: int | None,
               title: str, summary: str, today: date) -> dict[str, Any] | None:
    remind_on = reminder_date(due, kind, lead_days, today)
    if remind_on is None:
        return None
    action = _action_text(due=due, kind=kind, action_required=action_required,
                          title=title, summary=summary, email=email)
    return {
        "id": task_id,
        "user": user,
        "when": {"at": REMINDER_AT, "date": remind_on.isoformat()},
        "once": True,
        "push": push_for(kind),
        "failure_mode": "queue",
        "action": action,
        "source": {"type": "email", "message_id": email.id,
                   "thread_id": email.thread_id},
        "email": {"due": due.isoformat(), "kind": kind, "title": title,
                  "action_required": bool(action_required),
                  "subject": email.subject, "from": email.sender},
    }


def _action_text(*, due: date, kind: str, action_required: bool, title: str,
                 summary: str, email: Any) -> str:
    day = f"{due.isoformat()} ({due.strftime('%A')})"
    if kind == "birthday":
        lead = f"Send the user a short reminder that this birthday is coming up on {day}: {title}."
    elif kind == "event":
        lead = f"Send the user a short note that this event is coming up on {day}: {title}."
    elif action_required:
        lead = (f"Send the user a short reminder that this is due on {day} and "
                f"needs action: {title}.")
    else:
        lead = f"Send the user a short reminder that this is due on {day}: {title}."
    detail = (summary or "").strip()
    origin = f'From email "{email.subject}" from {email.sender}.'
    return " ".join(part for part in (lead, detail, origin,
                                      "Keep it to two sentences.") if part)


def apply_deadline(schedule_path: Path | str, *, user: str, email: Any,
                   deadline: dict[str, Any], summary: str,
                   today: date) -> dict[str, Any]:
    """Create the reminder task for one email's primary due date."""
    due = date.fromisoformat(deadline["date"])
    kind = deadline["kind"]
    title = (deadline.get("title") or summary or email.subject or "Email").strip()
    task_id = task_id_for(email.id)
    task = build_task(
        task_id=task_id, user=user, email=email, due=due, kind=kind,
        action_required=bool(deadline.get("action_required")),
        lead_days=deadline.get("lead_days"), title=title, summary=summary,
        today=today,
    )
    if task is None:
        return {"status": "overdue", "due": due.isoformat()}
    try:
        schedule.add(schedule_path, task)
    except schedule.ScheduleError as exc:
        if "already exists" in str(exc):
            return {"status": "duplicate", "task_id": task_id}
        raise
    return {"status": "scheduled", "task_id": task_id,
            "date": task["when"]["date"], "push": task["push"]}


def apply_reminder_ops(schedule_path: Path | str, ops: list[dict[str, Any]], *,
                       user: str, email: Any, summary: str,
                       today: date) -> list[dict[str, Any]]:
    """Apply update/cancel operations from the triager to existing tasks."""
    results: list[dict[str, Any]] = []
    for op in ops or []:
        verb = str(op.get("op") or "").strip().lower()
        task_id = str(op.get("task_id") or "").strip()
        if not task_id:
            results.append({"op": verb, "status": "missing_task_id"})
            continue
        try:
            existing = schedule.find(schedule_path, task_id)
        except schedule.ScheduleError as exc:
            results.append({"op": verb, "task_id": task_id,
                            "status": "error", "error": str(exc)})
            continue
        if existing is None:
            results.append({"op": verb, "task_id": task_id, "status": "not_found"})
            continue
        source = existing.get("source")
        if not (isinstance(source, dict) and source.get("type") == "email"
                and str(source.get("thread_id") or "") == email.thread_id
                and str(existing.get("user") or "") == str(user)):
            results.append({"op": verb, "task_id": task_id,
                            "status": "forbidden"})
            continue
        if verb == "cancel":
            removed = schedule.remove(schedule_path, task_id)
            results.append({"op": verb, "task_id": task_id,
                            "status": "cancelled" if removed else "not_found"})
            continue
        if verb == "update":
            results.append(_update(schedule_path, task_id, existing, op, user,
                                   email, summary, today))
            continue
        results.append({"op": verb, "task_id": task_id, "status": "invalid_op"})
    return results


def _update(schedule_path: Path | str, task_id: str, existing: dict[str, Any],
            op: dict[str, Any], user: str, email: Any, summary: str,
            today: date) -> dict[str, Any]:
    raw_date = op.get("date") or (existing.get("email") or {}).get("due")
    try:
        due = date.fromisoformat(str(raw_date))
    except (TypeError, ValueError):
        return {"op": "update", "task_id": task_id, "status": "invalid_date"}
    kind = str(op.get("kind") or (existing.get("email") or {}).get("kind")
               or "deadline")
    if kind not in {"deadline", "event", "birthday"}:
        kind = "deadline"
    title = str(op.get("title") or (existing.get("email") or {}).get("title")
                or existing.get("id") or "Reminder")
    task = build_task(
        task_id=task_id, user=existing.get("user") or user, email=email,
        due=due, kind=kind,
        action_required=bool(op.get("action_required", True)),
        lead_days=op.get("lead_days"), title=title, summary=summary,
        today=today,
    )
    if task is None:
        schedule.remove(schedule_path, task_id)
        return {"op": "update", "task_id": task_id, "status": "overdue",
                "due": due.isoformat()}
    schedule.update(schedule_path, task_id, {
        "when": task["when"], "action": task["action"],
        "push": task["push"], "email": task["email"],
        "source": {"type": "email", "message_id": email.id,
                   "thread_id": email.thread_id},
    })
    return {"op": "update", "task_id": task_id, "status": "updated",
            "date": task["when"]["date"], "push": task["push"]}
