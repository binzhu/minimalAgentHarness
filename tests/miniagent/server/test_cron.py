"""Cron: one-off tasks, push flag, failure queue, catch-up after downtime.

Run with:

    python3 -m unittest tests.miniagent.server.test_cron -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from miniagent.server.cron import CRON_MAX_CATCHUP, Cron, QUEUE_MAX_ATTEMPTS


class Session:
    def __init__(self) -> None:
        self.busy = False
        self.messages: list[str] = []

    def say(self, text: str, stop_reason: str = "scheduled") -> dict:
        if self.busy:
            return {"ok": False, "reason": "busy"}
        self.messages.append(text)
        return {"ok": True}


class Chat:
    def __init__(self) -> None:
        self.session = Session()


class Chats:
    def __init__(self) -> None:
        self._chats = {"alice": Chat(), "bob": Chat()}

    def get(self, chat_id: str) -> Chat:
        return self._chats[chat_id]


class Users:
    def all(self) -> list[dict]:
        return [{"id": "alice"}, {"id": "bob"}]


class Result:
    def __init__(self, text: str) -> None:
        self.text = text
        self.messages = []
        self.stop_reason = "final_answer"
        self.steps = 1
        self.error = None


class Operator:
    def __init__(self) -> None:
        self.messages: list[dict] = []
        self.fail = False
        self.reply = "Reminder text"

    def run(self, prompt: str, reasoning_effort: str | None = None) -> Result:
        if self.fail:
            raise RuntimeError("model down")
        return Result(self.reply)


class Push:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def notify(self, user_id: str, title: str, body: str = "", **kwargs) -> None:
        self.calls.append((user_id, title, body))


def stamp(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute).timestamp()


class CronTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.users_root = self.dir / "users"
        self.users_root.mkdir()
        self.state_path = self.dir / "cron-state.json"
        self.logs: list[str] = []
        self.chats = Chats()
        self.operator = Operator()
        self.push = Push()
        self.cron = Cron(
            self.users_root, self.state_path, self.chats, Users(),
            operator=self.operator, chat_id_of=lambda user_id: user_id,
            push=self.push, log=self.logs.append,
        )
        self._write({"interval": "30m", "tasks": []})

    def _write(self, payload: dict, user: str = "alice") -> None:
        folder = self.users_root / user / "cron"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "task.json").write_text(json.dumps(payload), encoding="utf-8")

    def _tasks(self, user: str = "alice") -> list[dict]:
        path = self.users_root / user / "cron" / "task.json"
        return json.loads(path.read_text(encoding="utf-8"))["tasks"]

    def _queue(self, user: str = "alice") -> list[dict]:
        path = self.users_root / user / "cron" / "queue.json"
        if not path.exists():
            return []
        return json.loads(path.read_text(encoding="utf-8"))["jobs"]

    def _tick(self, now: float) -> None:
        self.cron._tick(now)

    def _task(self, **overrides) -> dict:
        task = {
            "id": "email-1",
            "user": "alice",
            "when": {"at": "09:00", "date": "2026-12-15"},
            "once": True,
            "action": "Remind the user about the trip.",
        }
        task.update(overrides)
        return task

    def test_once_task_fires_and_is_removed(self) -> None:
        self._write({"interval": "30m", "tasks": [self._task()]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertTrue(self.push.calls)  # push is on by default
        self.assertEqual(self._tasks(), [])

    def test_once_task_fires_after_downtime_catch_up(self) -> None:
        self._write({"interval": "30m", "tasks": [self._task()]})
        # The window starts long after 09:00 on the due date.
        self.cron._last = stamp(2026, 12, 16, 10, 0)
        self._tick(stamp(2026, 12, 16, 10, 30))
        self.assertEqual(len(self.chats.get("alice").session.messages), 1)
        self.assertEqual(self._tasks(), [])

    def test_restart_fires_task_whose_time_passed_before_restart(self) -> None:
        """Regression: a task due between the persisted last tick and the
        restart must fire on the first tick after the restart, not be lost."""
        self._write({"interval": "30m", "tasks": [self._task()]})
        # The previous process ticked at 08:50; the machine restarted at 09:10,
        # one minute after the 09:00 job should have run.
        persisted = stamp(2026, 12, 15, 8, 50)
        self.state_path.write_text(
            json.dumps({"version": 1, "last_tick": persisted}), encoding="utf-8")
        restarted = Cron(
            self.users_root, self.state_path, self.chats, Users(),
            operator=self.operator, chat_id_of=lambda user_id: user_id,
            push=self.push, log=self.logs.append,
        )
        restarted._load()
        restarted._restore(stamp(2026, 12, 15, 9, 10))
        # The watermark survived: _restore must not clobber it with the
        # restart instant.
        self.assertEqual(restarted._last, persisted)
        self.assertEqual(
            json.loads(self.state_path.read_text(encoding="utf-8"))["last_tick"],
            persisted)
        restarted._tick(stamp(2026, 12, 15, 9, 11))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertEqual(self._tasks(), [])  # once task delivered and removed

    def test_restart_replay_is_capped_at_24_hours(self) -> None:
        """A week-long outage does not replay a week: the window is pulled
        forward to at most CRON_MAX_CATCHUP before the restart."""
        self._write({"interval": "30m", "tasks": []})
        now = stamp(2026, 12, 15, 9, 0)
        self.state_path.write_text(
            json.dumps({"version": 1, "last_tick": now - 7 * 86400}),
            encoding="utf-8")
        restarted = Cron(
            self.users_root, self.state_path, self.chats, Users(),
            operator=self.operator, chat_id_of=lambda user_id: user_id,
            push=self.push, log=self.logs.append,
        )
        restarted._load()
        restarted._restore(now)
        self.assertEqual(restarted._last, now - CRON_MAX_CATCHUP)
        # The state file was left alone: the loaded watermark persists.
        self.assertEqual(
            json.loads(self.state_path.read_text(encoding="utf-8"))["last_tick"],
            now - 7 * 86400)

    def test_restore_without_state_file_starts_at_now_and_saves(self) -> None:
        """No valid state file is a fresh start: the window begins at the
        restart instant and `now` is saved once."""
        self._write({"interval": "30m", "tasks": []})
        now = stamp(2026, 12, 15, 9, 0)
        self.cron._load()
        self.cron._restore(now)
        self.assertEqual(self.cron._last, now)
        self.assertEqual(
            json.loads(self.state_path.read_text(encoding="utf-8"))["last_tick"],
            now)

    def test_once_task_requires_a_date(self) -> None:
        self._write({"interval": "30m", "tasks": [
            self._task(when={"at": "09:00"})
        ]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        self.assertEqual(self.chats.get("alice").session.messages, [])
        self.assertEqual(len(self._tasks()), 1)  # kept so the operator can fix it

    def test_dated_task_does_not_fire_before_its_date(self) -> None:
        self._write({"interval": "30m", "tasks": [self._task()]})
        self.cron._last = stamp(2026, 12, 14, 8, 50)
        self._tick(stamp(2026, 12, 14, 9, 1))
        self.assertEqual(self.chats.get("alice").session.messages, [])
        self.assertEqual(len(self._tasks()), 1)

    def test_push_false_sends_chat_message_only(self) -> None:
        self._write({"interval": "30m", "tasks": [self._task(push=False)]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertEqual(self.push.calls, [])

    def test_ignore_failure_drops_once_task(self) -> None:
        self.operator.fail = True
        self._write({"interval": "30m", "tasks": [self._task()]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        self.assertEqual(self._tasks(), [])
        self.assertEqual(self._queue(), [])

    def test_queue_keeps_failed_job_and_retries_next_tick(self) -> None:
        self.operator.fail = True
        self._write({"interval": "30m", "tasks": [
            self._task(failure_mode="queue")
        ]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        jobs = self._queue()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["attempts"], 1)
        self.assertEqual(len(self._tasks()), 1)  # not delivered: task stays

        self.operator.fail = False
        self._tick(stamp(2026, 12, 15, 9, 31))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertEqual(self._queue(), [])
        self.assertEqual(self._tasks(), [])

    def test_queue_gives_up_after_three_failed_attempts(self) -> None:
        self.operator.fail = True
        self._write({"interval": "30m", "tasks": [
            self._task(failure_mode="queue")
        ]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        base = stamp(2026, 12, 15, 9, 1)
        for index in range(QUEUE_MAX_ATTEMPTS):
            self._tick(base + index * 1800)
        self.assertEqual(self._queue(), [])
        self.assertEqual(self._tasks(), [])

    def test_busy_chat_is_queued_without_counting_an_attempt(self) -> None:
        self.chats.get("alice").session.busy = True
        self._write({"interval": "30m", "tasks": [
            self._task(failure_mode="queue")
        ]})
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        jobs = self._queue()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["attempts"], 0)
        self.assertEqual(len(self._tasks()), 1)

        self.chats.get("alice").session.busy = False
        self._tick(stamp(2026, 12, 15, 9, 31))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertEqual(self._queue(), [])
        self.assertEqual(self._tasks(), [])

    def test_tasks_and_queues_are_per_user(self) -> None:
        self.operator.fail = True
        self._write({"interval": "30m", "tasks": [
            self._task(id="alice-task", user="alice", failure_mode="queue")
        ]}, user="alice")
        self._write({"interval": "30m", "tasks": [
            self._task(id="bob-task", user="bob", failure_mode="queue")
        ]}, user="bob")
        self.cron._last = stamp(2026, 12, 15, 8, 50)
        self._tick(stamp(2026, 12, 15, 9, 1))
        self.assertEqual(len(self._queue("alice")), 1)
        self.assertEqual(len(self._queue("bob")), 1)
        self.assertEqual(len(self._tasks("alice")), 1)
        self.assertEqual(len(self._tasks("bob")), 1)
        self.assertFalse((self.users_root / "queue.json").exists())
        self.assertFalse((self.users_root / "task.json").exists())

        self.operator.fail = False
        self._tick(stamp(2026, 12, 15, 9, 31))
        self.assertEqual(self.chats.get("alice").session.messages, ["Reminder text"])
        self.assertEqual(self.chats.get("bob").session.messages, ["Reminder text"])
        self.assertEqual(self._queue("alice"), [])
        self.assertEqual(self._queue("bob"), [])
        self.assertEqual(self._tasks("alice"), [])
        self.assertEqual(self._tasks("bob"), [])


if __name__ == "__main__":
    unittest.main()
