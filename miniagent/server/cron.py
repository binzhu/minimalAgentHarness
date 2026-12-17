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

Three task fields change what happens around that rule:

* `when.date` (YYYY-MM-DD) makes a task a one-off for that day, and `once: true`
  deletes the task after it has been delivered. A one-off that is already due
  when its tick arrives still fires — on the first tick after a restart, or the
  first tick after it was added late. A `once` task needs `when.date`.
* `push: false` delivers the message into the chat without ringing the phone
  (an event reminder is a chat message only). The default is `true`.
* `failure_mode: "queue"` keeps a job that could not be delivered in
  `users/<user>/cron/queue.json` and retries it on the next ticks, up to 3 attempts
  and 24 hours; the default, `ignore`, is the old best effort.

The rest is best effort by design:

* a chat that is mid-turn is skipped for this tick, never queued into,
* downtime IS replayed for tasks that fell due within the last 24 hours
  (see `CRON_MAX_CATCHUP`): the first tick after a restart fires each
  missed task once, late,
* a broken `users/<user>/cron/task.json` is logged and skipped — the window still
  advances, so fixing the file does not release a backlog,
* a task whose model call fails sends nothing and is logged; the next tick is
  a fresh chance.

Each user has `users/<user>/cron/task.json` and `users/<user>/cron/queue.json`.
All files are re-read every tick, so editing tasks or the interval needs no
restart. They are gitignored with the rest of `users/` because the schedule is
personal; `cron/sample.task.json` is the committed example.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import date, datetime, time as clock_time, timedelta
from pathlib import Path
from typing import Any, Callable

from ..agent.context import append_live, user_line
from ..agent.worklog import write_worklog
from ..knowledge.prompt import compose_live
from ..schedule import ScheduleError, remove as remove_task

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

# A queued job gives up after this many failed attempts, or this many seconds
# after it was first due, whichever comes first.
QUEUE_MAX_ATTEMPTS = 3
QUEUE_MAX_AGE = 24 * 3600.0

# A restart replays at most this much of the past: the persisted last-tick
# watermark survives restarts, but is pulled forward to at most 24 hours
# ago so a machine off for a week does not dump a week of messages.
CRON_MAX_CATCHUP = 24 * 3600.0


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


Rule = tuple[int, int, set[int], date | None]


def _parse_when(when: object) -> Rule | None:
    """`{"at": "09:00", "day": "sat"}` -> (hour, minute, weekdays, date).

    `date` (YYYY-MM-DD) makes it a one-off on that day; `day`/`days` are then
    not allowed beside it, because a rule cannot be both one day and a weekday.
    """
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

    on_date: date | None = None
    if when.get("date") is not None:
        try:
            on_date = date.fromisoformat(str(when.get("date")).strip())
        except ValueError:
            return None

    days: set[int] = set()
    for key in ("day", "days"):
        value = when.get(key)
        if value is None:
            continue
        if on_date is not None:
            return None  # date and day together are ambiguous
        for name in value if isinstance(value, list) else [value]:
            index = _WEEKDAYS.get(str(name).strip().lower())
            if index is None:
                return None  # a typo in a day name must not silently mean "every day"
            days.add(index)
    return hour, minute, days or set(range(7)), on_date


def crossed(when: Rule, last: float, now: float) -> datetime | None:
    """The instant this rule names inside `(last, now]`, or `None`.

    It is the whole rule engine: a clock time on a set of weekdays (or on one
    date), matched against the window between two ticks.
    """
    hour, minute, days, on_date = when
    if on_date is not None:
        moment = datetime(on_date.year, on_date.month, on_date.day, hour, minute)
        return moment if last < moment.timestamp() <= now else None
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


def remove_task_safe(path: Path, task_id: str,
                      log: Callable[[str], None]) -> bool:
    """Remove a one-off task; a schedule write error is logged, never raised."""
    try:
        return remove_task(path, task_id)
    except ScheduleError as exc:
        log(f"cron: could not remove once task {task_id}: {exc}")
        return False


def _moment_of(when: Rule) -> datetime | None:
    """The exact instant a dated rule names, or `None` for a weekday rule."""
    hour, minute, _days, on_date = when
    if on_date is None:
        return None
    return datetime(on_date.year, on_date.month, on_date.day, hour, minute)


def describe(when: Rule) -> str:
    """`09:00` / `17:00 on sat` / `09:00 on 2026-12-15` — for the prompt."""
    hour, minute, days, on_date = when
    stamp = f"{hour:02d}:{minute:02d}"
    if on_date is not None:
        return f"{stamp} on {on_date.isoformat()}"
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

    def __init__(self, users_root: Path | str, state_path: Path | str,
                 chats: Any, users: Any, operator: Any = None,
                 log: Callable[[str], None] | None = None,
                 chat_id_of: Callable[[str], str] | None = None,
                 push: Any = None,
                 knowledge_injection: Callable[[str, Any], str | None] | None = None,
                 activity: Any | None = None,
                 toolbox_for: Callable[[str], Any] | None = None) -> None:
        self.users_root = Path(users_root)
        self.activity = activity
        self.state_path = Path(state_path)
        self.chats = chats
        self.users = users
        self.operator = operator
        # Optional per-user toolbox: each job runs inside its owner's scope
        # and sandbox instead of the shared, full-workspace toolbox.
        self.toolbox_for = toolbox_for
        # Optional per-user knowledge block for the job's live context. The
        # server passes it only when the cron profile sets inject_knowledge.
        self.knowledge_injection = knowledge_injection
        # The server's `PushSender`, when there is one: a delivered job also
        # rings the recipient's phone. `None` keeps cron usable on its own.
        self.push = push
        # A task names a user, but a user now has several chats. The job speaks
        # in that user's main chat — the persistent one — which the server
        # answers with through this callable.
        self.chat_id_of = chat_id_of or (lambda user_id: user_id)
        self.log = log or (lambda message: print(message, flush=True))

        # Undeliverable jobs for `failure_mode: "queue"`, one queue per user
        # beside that user's task file. Only this ticker writes them.
        self._queues: dict[str, list[dict[str, Any]]] = {}

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._next = 0.0
        self._last = 0.0
        self._mtime: dict[Path, float] = {}
        self._interval = DEFAULT_INTERVAL
        self._complaints: set[str] = set()

    # -- lifecycle ---------------------------------------------------------- #

    def start(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        # Read first, so the restart window is clamped by CRON_MAX_CATCHUP
        # rather than the default one.
        self._load()
        self._restore(now)
        # Tick right away when the watermark is behind: a task that fell due
        # before the restart should not wait another interval to fire.
        self._next = min(now, self._last + self.interval())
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

    def _tasks_path(self, user_id: str) -> Path:
        return self.users_root / user_id / "cron" / "task.json"

    def _queue_path(self, user_id: str) -> Path:
        return self.users_root / user_id / "cron" / "queue.json"

    def _user_dirs(self) -> list[Path]:
        try:
            children = sorted(self.users_root.iterdir())
        except OSError:
            return []
        return [child for child in children
                if child.is_dir() and (
                    (child / "cron" / "task.json").exists()
                    or (child / "cron" / "queue.json").exists())]

    def _load_file(self, path: Path) -> tuple[float, list[dict]] | None:
        """One user's task list, or `None` when the file cannot be used."""
        try:
            stat = path.stat()
        except OSError:
            return None
        if stat.st_mtime != self._mtime.get(path):
            self._mtime[path] = stat.st_mtime
            self._complaints.clear()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._complain(f"broken:{path}", f"cron: cannot read {path}: {exc}")
            return None
        tasks = payload.get("tasks") if isinstance(payload, dict) else None
        if not isinstance(tasks, list):
            self._complain(f"shape:{path}",
                           f'cron: {path} needs a "tasks" list')
            return None
        interval = parse_interval(payload.get("interval")) or DEFAULT_INTERVAL
        return interval, [task for task in tasks if isinstance(task, dict)]

    def _load(self) -> list[tuple[str, dict, Path]]:
        """Every user's tasks and the shortest interval among the files."""
        files = [(child.name, child / "cron" / "task.json")
                 for child in self._user_dirs()
                 if (child / "cron" / "task.json").exists()]
        if not files:
            self._complain("missing",
                           f"cron: no {self.users_root}/<user>/cron/task.json; "
                           f"nothing scheduled")
        found: list[tuple[str, dict, Path]] = []
        intervals: list[float] = []
        for user_id, path in files:
            config = self._load_file(path)
            if config is None:
                continue
            interval, tasks = config
            intervals.append(interval)
            found.extend((user_id, task, path) for task in tasks)
        self._interval = min(intervals) if intervals else DEFAULT_INTERVAL
        return found

    def _complain(self, key: str, message: str) -> None:
        """Log a config problem once per version of the file, not once a tick."""
        if key in self._complaints:
            return
        self._complaints.add(key)
        self.log(message)

    # -- state -------------------------------------------------------------- #

    def _restore(self, now: float) -> None:
        """Continue the window where the last tick left off.

        The persisted watermark survives a restart, so a task whose time
        passed between the last tick and the restart still fires — late, on
        the first tick after the restart. The replay is bounded: the window
        is pulled forward to at most `CRON_MAX_CATCHUP` (24 hours) ago, so a
        machine off for a week does not dump a week of messages. Since the
        window rule is time-of-day based, a daily task fires at most once per
        crossing even inside that cap. With no valid state file, the restart
        instant is the fresh start. The state file is only written when there
        was no valid watermark to keep; otherwise the file is left alone and
        the first tick saves normally.
        """
        loaded = 0.0
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            loaded = float(payload.get("last_tick") or 0)
        except (OSError, ValueError, TypeError, AttributeError):
            loaded = 0.0
        if loaded:
            self._last = max(loaded, now - CRON_MAX_CATCHUP)
        else:
            self._last = now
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
        """One tick: queued retries first, then every task the window crossed.

        Jobs run here, on this thread, one after another. That is deliberate:
        the window is measured from the tick's own start time, so a slow model
        delays the next tick but never loses a rule — and two jobs can never
        race over the same conversation.
        """
        last, self._last = self._last, now
        self._queues = self._load_queues()
        try:
            self._retry_queued(now)
            # Read the task list after the retries: a delivered or dropped
            # one-off may just have been removed from the file, and the stale
            # copy must not fire it a second time.
            for user_id, task, tasks_path in self._load():
                self._fire_due(task, user_id, tasks_path, last, now)
        finally:
            self._save_queues()
        self._save(now)

    # -- queue -------------------------------------------------------------- #

    def _load_queues(self) -> dict[str, list[dict[str, Any]]]:
        queues: dict[str, list[dict[str, Any]]] = {}
        for folder in self._user_dirs():
            try:
                payload = json.loads((folder / "cron" / "queue.json")
                                     .read_text(encoding="utf-8"))
            except (OSError, ValueError):
                queues[folder.name] = []
                continue
            jobs = payload.get("jobs") if isinstance(payload, dict) else None
            queues[folder.name] = (
                [dict(job) for job in jobs if isinstance(job, dict)]
                if isinstance(jobs, list) else [])
        return queues

    def _save_queues(self) -> None:
        for user_id, jobs in self._queues.items():
            path = self._queue_path(user_id)
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                temp = path.with_name(path.name + ".tmp")
                temp.write_text(json.dumps({"version": 1, "jobs": jobs},
                                           indent=2, ensure_ascii=False),
                                encoding="utf-8")
                os.replace(temp, path)
            except OSError as exc:
                self.log(f"cron: could not write {path}: {exc}")

    def _queued(self, task_id: str, user_id: str) -> bool:
        return any(job.get("task_id") == task_id
                   for job in self._queues.get(user_id, []))

    def _enqueue(self, user_id: str, task: dict, task_id: str, prompt: str,
                 push: bool, attempts: int, now: float) -> None:
        jobs = self._queues.setdefault(user_id, [])
        if self._queued(task_id, user_id):
            return
        jobs.append({
            "task_id": task_id,
            "user_id": user_id,
            "prompt": prompt,
            "push": push,
            "once": task.get("once") is True,
            "attempts": attempts,
            "first_at": now,
            "queued_at": now,
        })
        self.log(f"cron: {task_id} queued for {user_id}")

    def _retry_queued(self, now: float) -> None:
        for user_id, jobs in list(self._queues.items()):
            if not jobs:
                continue
            still: list[dict[str, Any]] = []
            for job in jobs:
                task_id = str(job.get("task_id") or "task")
                first_at = float(job.get("first_at") or now)
                attempts = int(job.get("attempts") or 0)
                if now - first_at > QUEUE_MAX_AGE:
                    self.log(f"cron: {task_id} dropped after 24h in queue ({user_id})")
                    if job.get("once"):
                        self._complete_once(user_id, task_id, skip=job)
                    continue
                if attempts >= QUEUE_MAX_ATTEMPTS:
                    self.log(f"cron: {task_id} dropped after {attempts} attempts ({user_id})")
                    if job.get("once"):
                        self._complete_once(user_id, task_id, skip=job)
                    continue
                outcome = self._run(user_id, task_id,
                                    str(job.get("prompt") or ""),
                                    send_push=bool(job.get("push", True)))
                if outcome == "delivered":
                    if job.get("once"):
                        self._complete_once(user_id, task_id, skip=job)
                    continue
                if outcome == "busy":
                    still.append(job)  # the job never ran; wait for a free chat
                    continue
                attempts += 1
                if attempts >= QUEUE_MAX_ATTEMPTS:
                    self.log(f"cron: {task_id} dropped after {attempts} attempts ({user_id})")
                    if job.get("once"):
                        self._complete_once(user_id, task_id, skip=job)
                    continue
                job["attempts"] = attempts
                still.append(job)
            self._queues[user_id] = still

    def _complete_once(self, user_id: str, task_id: str,
                       skip: dict[str, Any] | None = None) -> None:
        """Delete a delivered one-off task, once nothing else is queued for it."""
        if any(job is not skip and job.get("task_id") == task_id
               for job in self._queues.get(user_id, [])):
            return
        if remove_task_safe(self._tasks_path(user_id), task_id, self.log):
            self.log(f"cron: once task {task_id} removed after delivery")

    # -- firing ------------------------------------------------------------- #

    def _fire_due(self, task: dict, user_id: str, tasks_path: Path,
                  last: float, now: float) -> None:
        task_id = str(task.get("id") or "task")
        when = _parse_when(task.get("when"))
        if when is None:
            self._complain(f"when:{user_id}:{task_id}",
                           f"cron: task \"{task_id}\" needs when.at as HH:MM "
                           f"(and an optional day, or when.date as YYYY-MM-DD); skipped")
            return
        once = task.get("once") is True
        if once and when[3] is None:
            self._complain(f"once:{user_id}:{task_id}",
                           f"cron: task \"{task_id}\" is once but needs when.date "
                           f"as YYYY-MM-DD; skipped")
            return
        action = str(task.get("action") or "").strip()
        if not action:
            self._complain(f"action:{user_id}:{task_id}",
                           f"cron: task \"{task_id}\" needs an action; skipped")
            return
        moment = crossed(when, last, now)
        if once and moment is None:
            # Catch-up: a one-off that is already due still fires on the first
            # tick that sees it — after a restart, or after it was added late.
            due = _moment_of(when)
            if due is not None and due.timestamp() <= now:
                moment = due
        if moment is None:
            return

        prompt = self._prompt(task_id, when, moment, action)
        push = task.get("push") is not False
        failure_mode = ("queue" if str(task.get("failure_mode") or "").strip().lower()
                        == "queue" else "ignore")
        if once and self._queued(task_id, user_id):
            return  # already waiting in the queue; retries own it
        outcome = self._run(user_id, task_id, prompt, send_push=push)
        if outcome == "delivered":
            if once:
                self._complete_once(user_id, task_id)
        elif outcome == "busy":
            if failure_mode == "queue":
                self._enqueue(user_id, task, task_id, prompt, push, 0, now)
            # otherwise leave a once task for the next tick
        else:  # failed
            if failure_mode == "queue":
                self._enqueue(user_id, task, task_id, prompt, push, 1, now)
            elif once:
                self.log(f"cron: once task {task_id} dropped after failure "
                         f"for {user_id}")
                remove_task_safe(tasks_path, task_id, self.log)

    def _run(self, user_id: str, task_id: str, prompt: str,
             send_push: bool = True) -> str:
        """Run one job and deliver its reply. Returns delivered/busy/failed."""
        chat_id = self.chat_id_of(user_id)
        if self.activity is not None and not self.activity.is_quiet():
            self.log(f"cron: {task_id} skipped {chat_id} "
                     f"(recent chat turn)")
            return "busy"
        chat = self.chats.get(chat_id)
        # Skipping a busy conversation is the point of "best effort": a turn
        # already running may be the user's, and injecting into it would put a
        # scheduled question in the middle of their sentence.
        if chat.session.busy:
            self.log(f"cron: {task_id} skipped {chat_id} (turn in progress)")
            return "busy"
        if self.operator is None:
            self.log(f"cron: {task_id} skipped {chat_id} (no operator agent)")
            return "failed"

        # One job, one context. A task must not inherit the previous task's
        # tool results, or "summarise the status folder" starts from whatever
        # answer was given an hour ago.
        del self.operator.messages[:]
        had_live = hasattr(self.operator, "live_context")
        base_live = getattr(self.operator, "live_context", None)
        base_toolbox = getattr(self.operator, "toolbox", None)
        job_toolbox = None
        if self.toolbox_for is not None:
            try:
                job_toolbox = self.toolbox_for(user_id)
            except Exception as exc:  # noqa: BLE001 - fail closed, never run unscoped
                self.log(f"cron: {task_id} has no scoped toolbox for {user_id}: "
                         f"{type(exc).__name__}: {exc}")
                return "failed"
            self.operator.toolbox = job_toolbox

        def live() -> str | None:
            base = base_live() if base_live is not None else None
            base = append_live(base, user_line(user_id))
            if self.knowledge_injection is not None:
                try:
                    block = self.knowledge_injection(user_id, self.operator)
                except Exception as exc:  # noqa: BLE001 - injection is best effort
                    self.log(f"cron: knowledge injection failed for {user_id}: "
                             f"{type(exc).__name__}: {exc}")
                    block = None
                base = compose_live(base, block)
            return base

        self.operator.live_context = live
        try:
            # No thinking: a job is one instruction, and a reasoning pass on it
            # is latency and, on a small model, invention.
            result = self.operator.run(prompt, reasoning_effort="off")
        except Exception as exc:  # noqa: BLE001 - a job must not kill the ticker
            self._worklog(task_id, chat_id, prompt, [], "error", 0,
                          f"{type(exc).__name__}: {exc}")
            self.log(f"cron: {task_id} failed for {chat_id}: "
                     f"{type(exc).__name__}: {exc}")
            return "failed"
        finally:
            if self.toolbox_for is not None and base_toolbox is not None:
                self.operator.toolbox = base_toolbox
            if had_live:
                self.operator.live_context = base_live
            else:
                delattr(self.operator, "live_context")

        # The job's own context, kept out of the chat: only the reply is
        # delivered. A failed write is logged and never blocks the message.
        self._worklog(task_id, chat_id, prompt, result.messages,
                      result.stop_reason, result.steps, result.error)

        text = (result.text or "").strip()
        if not text:
            self.log(f"cron: {task_id} produced no message for {chat_id} "
                     f"({result.stop_reason})")
            return "failed"
        delivered = chat.session.say(text, stop_reason="scheduled")
        if not delivered.get("ok"):
            reason = delivered.get("reason")
            self.log(f"cron: {task_id} could not reach {chat_id} ({reason})")
            return "busy" if reason == "busy" else "failed"
        self.log(f"cron: {task_id} -> {chat_id}")
        if send_push and self.push is not None:
            # A notification, not a second delivery: the message already
            # landed in the chat above. The banner shows just the icon and
            # title; the full text rides in the payload as `data`, available
            # to the click handler. `notify` never blocks or raises.
            self.push.notify(user_id, "Franky", text,
                             url=f"/?chat={chat_id}",
                             tag=f"franky-chat:{chat_id}")
        return "delivered"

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

    def _prompt(self, task_id: str, when: Rule,
                moment: datetime, action: str) -> str:
        return (f"Job \"{task_id}\": the rule \"{describe(when)}\" matched at "
                f"{moment:%H:%M} and this job fired on its own.\n\n{action}")
