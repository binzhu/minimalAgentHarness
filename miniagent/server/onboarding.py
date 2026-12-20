"""First sign-in onboarding, and the Gmail connected notice.

A user's very first sign-in gets two things, once:

* a welcome message at the top of their main chat, or the user's own list of
  messages from `welcome` in `users.json`, sent in order with a short typing
  pause before each,
* a one-time cron task for 10:00 the next day, asking them to connect Gmail
  with the connect link.

Whether onboarding has run is kept in `users/<user>/onboarding.json`. An
existing account (a folder that already has data) is recorded there without
getting the welcome or the task, so an upgrade does not re-onboard old users.
The per-user `welcome` list stays on the `users.json` row after it is sent.

The Gmail connected chat notice lives in the server's Gmail connect handler,
because it runs on every successful connect, not only during first sign-in.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..log import log
from ..schedule import ScheduleError, add as add_task, find as find_task, remove as remove_task


TASK_ID = "connect-gmail"

# How long the typing dots show before each welcome message, in seconds.
WELCOME_DELAY = 0.5


def welcome_text(name: str) -> str:
    who = (name or "").strip() or "there"
    return (f"Hi {who}, welcome to the chat. I am Franky, your helpful family "
            "assistant. You can ask me anything, any time.")


def welcome_messages(user: dict[str, Any]) -> list[str]:
    """The welcome messages for one user, in order.

    A `welcome` list on the `users.json` row is personal: each item is one
    message, and `{name}` becomes the user's name. Without the list, the
    default single message is used.
    """
    name = str(user.get("name") or "").strip()
    who = name or "there"
    custom = user.get("welcome")
    if isinstance(custom, list):
        messages = [item.strip().replace("{name}", who) for item in custom
                    if isinstance(item, str) and item.strip()]
        if messages:
            return messages
    return [welcome_text(name)]


def reminder_action(link: str) -> str:
    return (
        "Send the user one short, friendly message asking them to connect "
        "their Gmail account so you can help with their email. Include this "
        "link on its own line:\n"
        f"{link}\n"
        "Reply with only the message text."
    )


def _has_data(folder: Path) -> bool:
    """True when an existing user folder already holds something."""
    if not folder.is_dir():
        return False
    for child in folder.iterdir():
        if child.is_dir():
            if any(child.iterdir()):
                return True
        elif child.name != "onboarding.json":
            return True
    return False


class Onboarding:
    """Welcome a new user once, schedule the Gmail reminder, and notify on connect."""

    def __init__(self, userdata: Any, chats_index: Any, chats: Any,
                 origin: str = "", delay: float = WELCOME_DELAY) -> None:
        self.userdata = userdata
        self.chats_index = chats_index
        self.chats = chats
        self.delay = max(0.0, float(delay))
        self.origin = (origin or "").rstrip("/")

    def _marker_path(self, user_id: str) -> Path:
        return self.userdata.user_dir(user_id) / "onboarding.json"

    def _mark(self, user_id: str, data: dict[str, Any]) -> None:
        path = self._marker_path(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)

    def _main_chat(self, user_id: str) -> Any:
        chat_id = (self.chats_index.main_id(user_id)
                   or self.chats_index.list(user_id)[0]["id"])
        return self.chats.get(chat_id)

    def _deliver_welcome(self, user_id: str, messages: list[str]) -> None:
        """Send the welcome messages in order. The list stays in users.json."""
        try:
            chat = self._main_chat(user_id)
            result = chat.session.say_many(messages, delay=self.delay,
                                           stop_reason="scheduled")
            if not result.get("ok"):
                log(f"onboarding: message not delivered for {user_id}: "
                    f"{result.get('message')}")
        except Exception as exc:  # noqa: BLE001 - login must not fail on a message
            log(f"onboarding: message failed for {user_id}: "
                f"{type(exc).__name__}: {exc}")

    def _schedule_reminder(self, user_id: str) -> str:
        tomorrow = (datetime.now() + timedelta(days=1)).date().isoformat()
        link = f"{self.origin}/gmail/google" if self.origin else "/gmail/google"
        task = {
            "id": TASK_ID,
            "when": {"at": "10:00", "date": tomorrow},
            "once": True,
            "push": True,
            "failure_mode": "queue",
            "action": reminder_action(link),
        }
        path = self.userdata.cron(user_id) / "task.json"
        try:
            if find_task(path, TASK_ID) is None:
                add_task(path, task)
        except ScheduleError as exc:
            log(f"onboarding: could not schedule Gmail reminder for "
                f"{user_id}: {exc}")
        return tomorrow

    def on_sign_in(self, user: dict[str, Any]) -> bool:
        """Run first sign-in onboarding. Returns True when it ran."""
        user_id = str(user.get("id") or "")
        if not user_id:
            return False
        marker = self._marker_path(user_id)
        if marker.exists():
            return False
        folder = self.userdata.user_dir(user_id)
        first = not _has_data(folder)
        self.userdata.ensure(user_id)
        if not first:
            # An old account with data: record it as already onboarded.
            self._mark(user_id, {"onboarded": False, "existing": True,
                                  "time": time.time()})
            return False
        messages = welcome_messages(user)
        reminder_date = self._schedule_reminder(user_id)
        self._mark(user_id, {
            "onboarded": True,
            "time": time.time(),
            "gmailReminderDate": reminder_date,
        })
        # On its own thread: the login redirect must not wait for the typing
        # pauses, and the page can connect in time to see the dots.
        threading.Thread(
            target=self._deliver_welcome, args=(user_id, messages),
            name="onboarding-welcome", daemon=True,
        ).start()
        return True

    def cancel_gmail_reminder(self, user_id: str) -> None:
        """Remove the pending first-sign-in Gmail reminder, if one exists."""
        path = self.userdata.cron(user_id) / "task.json"
        try:
            if find_task(path, TASK_ID) is not None:
                remove_task(path, TASK_ID)
        except ScheduleError as exc:
            log(f"onboarding: could not remove Gmail reminder for "
                f"{user_id}: {exc}")
