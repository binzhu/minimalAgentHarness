"""Proactive messages: one ticker, a task list, and rules that are just times.

The decision to send is never the model's. A tick keeps the instant of the
previous tick, and a task fires when a clock time it names falls inside that
window:

    last_tick < 09:00 <= now

So with a 30 minute interval, the tick at 09:00 fires "good morning" and the
tick at 09:30 does not — the same arithmetic whether the tick ran at 08:59, at
09:00, or two minutes late. Nothing is guessed, and a task cannot fire twice.

Only *after* that, for tasks that matched, is a model asked to do something.
It is a different agent from the chat one (`agents/cron/system_prompt.md`, no history,
thinking off): a job is one instruction to carry out, and the household
assistant's persona and forty messages of conversation only make that harder.
Its answer is delivered into the recipient's conversation as a message from the
agent (`Session.say`), so the job never speaks in the user's own voice and
never leaves a half-finished turn behind.

Best effort by design, which is why it is all skips rather than queues:

* a chat that is mid-turn is skipped for this tick, never queued into,
* downtime is not replayed: on startup the previous tick is pulled forward to
  at most one interval ago, so a restart neither double-fires nor bursts,
* a broken `task.json` is logged and the tick does nothing — the window still
  advances, so fixing the file does not release a backlog,
* a task whose model call fails sends nothing and is logged; the next tick is
  a fresh chance.

`cron/task.json` is re-read every tick, so editing tasks or the interval needs
no restart. It is gitignored because the schedule is personal;
`cron/sample.task.json` is the committed example.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from ..agent.worklog import write_worklog

# Weekday names as people write them, to `datetime.weekday()`.
_WEEKDAYS = {
    "mon": 0, "monday": 0,
    "tue": 1, "tues": 1, "tuesday": 1,
    "wed": 2, "weds": 2, "wednesday": 2,
    "thu": 3, "thur": 3, "thurs": 3, "thursday": 3,
    "fri": 4, "friday": 4,
    "sat": 5, "saturday": 5,
    "sun": 6, "sunday": 6,
}

_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

DEFAULT_INTERVAL = 300.0


def parse_interval(text: object) -> float | None:
    """`"5m"`, `"30m"`, `"1h"`, `"2d"` — a duration, not a cron expression."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return float(text) if text > 0 else None
    raw = str(text or "").strip().lower()
    if not raw:
        return None
    unit = raw[-1]
    if unit not in _UNIT_SECONDS:
        return None
    try:
        amount = float(raw[:-1])
    except ValueError:
        return None
    seconds = amount * _UNIT_SECONDS[unit]
    return seconds if seconds > 0 else None


def _parse_when(when: object) -> tuple[int, int, set[int]] | None:
    """`{"at": "09:00", "day": "sat"}` -> (hour, minute, weekdays)."""
    if not isinstance(when, dict):
        return None
    raw = str(when.get("at") or "").strip()
    try:
        hour_text, minute_text = raw.split(":")
        hour, minute = int(hour_text), int(minute_text)
    except ValueError:
        return None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        return None

    days: set[int] = set()
    for key in ("day", "days"):
        value = when.get(key)
        if value is None:
            continue
        for name in value if isinstance(value, list) else [value]:
            index = _WEEKDAYS.get(str(name).strip().lower())
            if index is None:
                return None  # a typo in a day name must not silently mean "every day"
            days.add(index)
    return hour, minute, days or set(range(7))


def crossed(when: tuple[int, int, set[int]], last: float, now: float) -> datetime | None:
    """The instant this rule names inside `(last, now]`, or `None`.

    It is the whole rule engine: a clock time on a set of weekdays, matched
    against the window between two ticks.
    """
    hour, minute, days = when
    first = datetime.fromtimestamp(last).date()
    final = datetime.fromtimestamp(now).date()
    day: date = first
    while day <= final:
        if day.weekday() in days:
            moment = datetime(day.year, day.month, day.day, hour, minute)
            stamp = moment.timestamp()
            if last < stamp <= now:
                return moment
        day += timedelta(days=1)
    return None


def describe(when: tuple[int, int, set[int]]) -> str:
    """`09:00` / `17:00 on sat` — for the prompt and for the log."""
    hour, minute, days = when
    stamp = f"{hour:02d}:{minute:02d}"
    if len(days) == 7:
        return f"{stamp} any day"
    names = [name for name, index in (("mon", 0), ("tue", 1), ("wed", 2),
                                      ("thu", 3), ("fri", 4), ("sat", 5),
                                      ("sun", 6)) if index in days]
    return f"{stamp} on {', '.join(names)}"


class Cron:
    """The ticker. One thread, one JSON file, no queue and no catch-up.

    `chats` is the server's `ChatRegistry` and `users` its `UserStore`; both are
    read live, so a user added while the server runs is a recipient. `operator`
    is the agent the jobs run on — a plain `Agent` whose messages are cleared
    before every job, so it has a prompt and the tools and nothing else.
    """

    def __init__(self, tasks_path: Path | str, state_path: Path | str,
                 chats: Any, users: Any, operator: Any = None,
                 log: Callable[[str], None] | None = None,
                 chat_id_of: Callable[[str], str] | None = None,
                 push: Any = None) -> None:
        self.tasks_path = Path(tasks_path)
        self.state_path = Path(state_path)
        self.chats = chats
        self.users = users
        self.operator = operator
        # The server's `PushSender`, when there is one: a delivered job also
        # rings the recipient's phone. `None` keeps cron usable on its own.
        self.push = push
        # A task names a user, but a user now has several chats. The job speaks
        # in that user's main chat — the persistent one — which the server
        # answers with through this callable.
        self.chat_id_of = chat_id_of or (lambda user_id: user_id)
        self.log = log or (lambda message: print(message, flush=True))

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next = 0.0
        self._last = 0.0
        self._mtime: float | None = None
        self._interval = DEFAULT_INTERVAL
        self._complaints: set[str] = set()

    # -- lifecycle ---------------------------------------------------------- #

    def start(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        # Read first, so the restart window is clamped by the configured
        # interval rather than the default one.
        self._load()
        self._restore(now)
        self._next = self._last + self.interval()
        self._thread = threading.Thread(target=self._loop, name="cron", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _loop(self) -> None:
        # Waking every second costs nothing and means an interval edited in
        # `task.json` takes effect without a restart.
        while not self._stop.wait(1.0):
            now = time.time()
            if now < self._next:
                continue
            try:
                self._tick(now)
            except Exception as exc:  # noqa: BLE001 - the ticker must outlive a bad task
                self.log(f"cron: tick failed: {type(exc).__name__}: {exc}")
            self._next = now + self._interval

    # -- config ------------------------------------------------------------- #

    def interval(self) -> float:
        return self._interval

    def _load(self) -> tuple[float, list[dict]] | None:
        """The task list, or `None` when the file cannot be used."""
        try:
            stat = self.tasks_path.stat()
        except OSError:
            self._complain("missing", f"cron: no {self.tasks_path}; nothing scheduled")
            return None
        if stat.st_mtime != self._mtime:
            self._mtime = stat.st_mtime
            self._complaints.clear()
        try:
            payload = json.loads(self.tasks_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._complain("broken", f"cron: cannot read {self.tasks_path}: {exc}")
            return None
        tasks = payload.get("tasks") if isinstance(payload, dict) else None
        if not isinstance(tasks, list):
            self._complain("shape", f"cron: {self.tasks_path} needs a \"tasks\" list")
            return None
        interval = parse_interval(payload.get("interval")) or DEFAULT_INTERVAL
        self._interval = interval
        return interval, [task for task in tasks if isinstance(task, dict)]

    def _complain(self, key: str, message: str) -> None:
        """Log a config problem once per version of the file, not once a tick."""
        if key in self._complaints:
            return
        self._complaints.add(key)
        self.log(message)

    # -- state -------------------------------------------------------------- #

    def _restore(self, now: float) -> None:
        """Pick up where the last tick left off, but never far in the past.

        Restarting is not an outage to make up for: the window is pulled
        forward to at most one interval, so a quick restart does not re-fire
        and a long one does not dump a backlog of "good mornings".
        """
        loaded = 0.0
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            loaded = float(payload.get("last_tick") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            loaded = 0.0
        self._last = max(loaded, now - self.interval()) if loaded else now
        self._save(now)

    def _save(self, now: float) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_name(self.state_path.name + ".tmp")
            temp.write_text(json.dumps({"version": 1, "last_tick": now},
                                       indent=2), encoding="utf-8")
            temp.replace(self.state_path)
        except OSError as exc:  # best effort: a read-only state file still ticks
            self.log(f"cron: could not write {self.state_path}: {exc}")

    # -- ticking ------------------------------------------------------------ #

    def _tick(self, now: float) -> None:
        """One tick: every task whose rule the window just crossed.

        Jobs run here, on this thread, one after another. That is deliberate:
        the window is measured from the tick's own start time, so a slow model
        delays the next tick but never loses a rule — and two jobs can never
        race over the same conversation.
        """
        config = self._load()
        last, self._last = self._last, now
        if config is not None:
            for task in config[1]:
                self._fire_due(task, last, now)
        self._save(now)

    def _fire_due(self, task: dict, last: float, now: float) -> None:
        task_id = str(task.get("id") or "task")
        when = _parse_when(task.get("when"))
        if when is None:
            self._complain(f"when:{task_id}",
                           f"cron: task \"{task_id}\" needs when.at as HH:MM "
                           f"(and an optional day); skipped")
            return
        action = str(task.get("action") or "").strip()
        if not action:
            self._complain(f"action:{task_id}",
                           f"cron: task \"{task_id}\" needs an action; skipped")
            return
        moment = crossed(when, last, now)
        if moment is None:
            return

        recipients = self._recipients(task.get("user"))
        if not recipients:
            self._complain(f"user:{task_id}",
                           f"cron: task \"{task_id}\" names no known user; skipped")
            return
        prompt = self._prompt(task_id, when, moment, action)
        for user_id in recipients:
            self._run(user_id, task_id, prompt)

    def _recipients(self, who: object) -> list[str]:
        name = str(who or "all").strip().lower()
        if name in {"", "all", "*"}:
            return [str(user["id"]) for user in self.users.all()]
        return [name]

    def _run(self, user_id: str, task_id: str, prompt: str) -> None:
        chat_id = self.chat_id_of(user_id)
        chat = self.chats.get(chat_id)
        # Skipping a busy conversation is the point of "best effort": a turn
        # already running may be the user's, and injecting into it would put a
        # scheduled question in the middle of their sentence.
        if chat.session.busy:
            self.log(f"cron: {task_id} skipped {chat_id} (turn in progress)")
            return
        if self.operator is None:
            self.log(f"cron: {task_id} skipped {chat_id} (no operator agent)")
            return

        # One job, one context. A task must not inherit the previous task's
        # tool results, or "summarise the status folder" starts from whatever
        # answer was given an hour ago.
        del self.operator.messages[:]
        try:
            # No thinking: a job is one instruction, and a reasoning pass on it
            # is latency and, on a small model, invention.
            result = self.operator.run(prompt, reasoning_effort="off")
        except Exception as exc:  # noqa: BLE001 - a job must not kill the ticker
            self._worklog(task_id, chat_id, prompt, [], "error", 0,
                          f"{type(exc).__name__}: {exc}")
            self.log(f"cron: {task_id} failed for {chat_id}: "
                     f"{type(exc).__name__}: {exc}")
            return

        # The job's own context, kept out of the chat: only the reply is
        # delivered. A failed write is logged and never blocks the message.
        self._worklog(task_id, chat_id, prompt, result.messages,
                      result.stop_reason, result.steps, result.error)

        text = (result.text or "").strip()
        if not text:
            self.log(f"cron: {task_id} produced no message for {chat_id} "
                     f"({result.stop_reason})")
            return
        delivered = chat.session.say(text, stop_reason="scheduled")
        if not delivered.get("ok"):
            self.log(f"cron: {task_id} could not reach {chat_id} "
                     f"({delivered.get('reason')})")
            return
        self.log(f"cron: {task_id} -> {chat_id}")
        if self.push is not None:
            # A notification, not a second delivery: the message already
            # landed in the chat above. The banner shows just the icon and
            # title; the full text rides in the payload as `data`, available
            # to the click handler. `notify` never blocks or raises.
            self.push.notify(user_id, "Franky", text,
                             url=f"/?chat={chat_id}",
                             tag=f"franky-chat:{chat_id}")

    def _worklog(self, task_id: str, chat_id: str, prompt: str,
                 messages: list[dict], stop_reason: str, steps: int,
                 error: str | None) -> None:
        """Keep the job's transcript out of the conversation it reports to."""
        try:
            write_worklog("cron", task=prompt, messages=messages,
                          stop_reason=stop_reason, steps=steps, error=error,
                          extra={"task_id": task_id, "chat_id": chat_id})
        except Exception as exc:  # noqa: BLE001 - a worklog must not fail a job
            self.log(f"cron: could not write worklog for {task_id} "
                     f"({chat_id}): {exc}")

    def _prompt(self, task_id: str, when: tuple[int, int, set[int]],
                moment: datetime, action: str) -> str:
        return (f"Job \"{task_id}\": the rule \"{describe(when)}\" matched at "
                f"{moment:%H:%M} and this job fired on its own.\n\n{action}")
