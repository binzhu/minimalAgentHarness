"""Gmail integration: text cleaning, prefilter, state, records, reminders, flow.

Run with:

    python3 -m unittest tests.miniagent.gmail.test_gmail -v
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

from miniagent.gmail.api import GmailError, HistoryExpired, MessageNotFound
from miniagent.gmail.auth import GmailTokenStore
from miniagent.server.oauth import Client
from miniagent.gmail.clean import clean_text, html_to_text, strip_quoted
from miniagent.gmail.message import parse_message
from miniagent.gmail.prefilter import skip_reason
from miniagent.gmail.queue import EmailQueue
from miniagent.gmail.records import EmailRecords
from miniagent.gmail.reminders import (
    apply_deadline,
    apply_reminder_ops,
    reminder_date,
)
from miniagent.gmail.service import EmailService, Notifier
from miniagent.gmail.state import GmailState
from miniagent.gmail.triage import TriageError, parse_outcome


def raw_message(mid: str = "m1", thread: str = "t1",
                sender: str = "School <school@example.com>",
                subject: str = "Sign-up due Friday",
                body: str = "Please sign up by Friday.",
                date: str = "Mon, 14 Dec 2026 10:00:00 -0500",
                labels: tuple[str, ...] = ("INBOX",),
                extra_headers: list[dict] | None = None) -> dict:
    data = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    headers = [
        {"name": "From", "value": sender},
        {"name": "To", "value": "alice@example.com"},
        {"name": "Subject", "value": subject},
        {"name": "Date", "value": date},
    ] + (extra_headers or [])
    return {
        "id": mid, "threadId": thread, "labelIds": list(labels),
        "internalDate": "1797000000000",
        "payload": {"mimeType": "text/plain", "headers": headers,
                    "body": {"data": data}},
    }


def outcome(**overrides) -> dict:
    base = {
        "category": "informational", "confidence": 0.9,
        "summary": "A notice.", "deadline": None, "reminders": [],
        "order": None, "notify": {"needed": False, "message": ""},
        "overdue": False,
    }
    base.update(overrides)
    return base


class CleanTest(unittest.TestCase):
    def test_html_to_text_keeps_paragraphs(self) -> None:
        text = html_to_text("<p>Hello&nbsp;<b>there</b></p><script>x()</script><p>Bye</p>")
        self.assertIn("Hello", text)
        self.assertIn("Bye", text)
        self.assertNotIn("x()", text)
        self.assertNotIn("<p>", text)

    def test_strip_quoted_drops_reply_and_quote_lines(self) -> None:
        raw = ("Count me in.\n\n> old message\nOn Mon, Dec 14, 2026 Someone wrote:\n> original\n")
        self.assertEqual(strip_quoted(raw).strip(), "Count me in.")

    def test_clean_text_drops_signature_and_caps(self) -> None:
        cleaned = clean_text("Body line\n-- \nAlice\nSent from my iPhone")
        self.assertEqual(cleaned, "Body line")
        self.assertTrue(clean_text("x" * 500, max_chars=100).endswith("[... cut ...]"))


class PrefilterTest(unittest.TestCase):
    def test_one_time_code_skipped(self) -> None:
        self.assertEqual(skip_reason("Your verification code", "Your code is 482913."), "otp")
        self.assertIsNone(skip_reason("School trip", "The trip costs $40."))

    def test_ad_skipped_but_transactional_bulk_mail_kept(self) -> None:
        headers = {"list-unsubscribe": "<https://example.com/unsub>"}
        self.assertEqual(skip_reason("Big sale 30% off", "Shop now!", headers), "ad")
        self.assertIsNone(skip_reason(
            "Your order confirmation",
            "Thanks for your order. Limited time offer inside.", headers))

    def test_plain_newsletter_without_promo_kept(self) -> None:
        headers = {"list-unsubscribe": "<https://example.com/unsub>"}
        self.assertIsNone(skip_reason("Class newsletter", "We painted today.", headers))


class MessageTest(unittest.TestCase):
    def test_parse_body_headers_and_labels(self) -> None:
        email = parse_message(raw_message(body="Hello school"))
        self.assertEqual(email.id, "m1")
        self.assertEqual(email.subject, "Sign-up due Friday")
        self.assertEqual(email.body, "Hello school")
        self.assertFalse(email.is_html)
        self.assertIsNotNone(email.date)


class StateRecordsTest(unittest.TestCase):
    def test_state_round_trip_and_dedupe(self) -> None:
        path = Path(tempfile.mkdtemp()) / "state.json"
        state = GmailState(path)
        state.set_history_id("123")
        state.mark_processed("m1")
        state.add_pending("m1", "Urgent")
        reloaded = GmailState(path)
        self.assertEqual(reloaded.history_id, "123")
        self.assertTrue(reloaded.is_processed("m1"))
        self.assertEqual(reloaded.pending()[0]["text"], "Urgent")
        reloaded.mark_notified("m1")
        self.assertTrue(reloaded.was_notified("m1"))
        self.assertEqual(reloaded.pending(), [])

    def test_records_appends_jsonl(self) -> None:
        records = EmailRecords(Path(tempfile.mkdtemp()) / "email")
        records.record({"message_id": "m1"})
        records.order({"message_id": "m2", "merchant": "Shop"})
        records.quarantine({"message_id": "m3", "reason": "low_confidence"})
        self.assertEqual(records.records()[0]["message_id"], "m1")
        self.assertEqual(records.orders()[0]["merchant"], "Shop")
        self.assertEqual(records.quarantined()[0]["reason"], "low_confidence")

    def test_queue_round_trip_and_dedupe(self) -> None:
        path = Path(tempfile.mkdtemp()) / "queue.json"
        queue = EmailQueue(path)
        self.assertTrue(queue.add({"message_id": "m1", "text": "Body"}))
        self.assertFalse(queue.add({"message_id": "m1", "text": "Again"}))
        reloaded = EmailQueue(path)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded.items()[0]["text"], "Body")
        self.assertTrue(reloaded.remove("m1"))
        self.assertEqual(len(EmailQueue(path)), 0)


class ReminderTest(unittest.TestCase):
    TODAY = date(2026, 12, 14)

    def test_reminder_date_rules(self) -> None:
        due = date(2026, 12, 20)
        self.assertEqual(reminder_date(due, "deadline", None, self.TODAY),
                         date(2026, 12, 18))  # 2 days before
        birthday = date(2026, 12, 25)
        self.assertEqual(reminder_date(birthday, "birthday", None, self.TODAY),
                         birthday - timedelta(days=7))
        self.assertEqual(reminder_date(date(2027, 2, 1), "deadline", 15, self.TODAY),
                         date(2027, 1, 17))
        self.assertEqual(reminder_date(date(2026, 12, 1), "deadline", None, self.TODAY), None)
        self.assertEqual(reminder_date(date(2026, 12, 15), "deadline", 2, self.TODAY),
                         self.TODAY)  # never in the past

    def test_event_task_has_no_push_and_once(self) -> None:
        path = Path(tempfile.mkdtemp()) / "task.json"
        email = parse_message(raw_message(thread="thread-1"))
        result = apply_deadline(
            path, user="alice", email=email, today=self.TODAY, summary="School event",
            deadline={"date": "2026-12-20", "kind": "event",
                      "action_required": False, "lead_days": None, "title": "Play"},
        )
        self.assertEqual(result["status"], "scheduled")
        task = json.loads(path.read_text(encoding="utf-8"))["tasks"][0]
        self.assertTrue(task["once"])
        self.assertFalse(task["push"])
        self.assertEqual(task["when"], {"at": "09:00", "date": "2026-12-18"})
        self.assertEqual(task["failure_mode"], "queue")
        self.assertEqual(task["source"]["thread_id"], "thread-1")

    def test_reminder_ops_cancel_update_and_forbid_other_tasks(self) -> None:
        path = Path(tempfile.mkdtemp()) / "task.json"
        path.write_text(json.dumps({"tasks": [
            {"id": "plain", "when": {"at": "09:00"}, "action": "hi"},
        ]}), encoding="utf-8")
        email = parse_message(raw_message(thread="thread-1", mid="m2"))
        apply_deadline(
            path, user="alice", email=email, today=self.TODAY, summary="Party",
            deadline={"date": "2026-12-20", "kind": "deadline",
                      "action_required": True, "lead_days": None, "title": "RSVP"},
        )
        task_id = "email-m2"

        results = apply_reminder_ops(path, [
            {"op": "cancel", "task_id": "plain"},
            {"op": "update", "task_id": task_id, "date": "2026-12-24",
             "kind": "deadline", "title": "RSVP moved"},
        ], user="alice", email=email, summary="Moved", today=self.TODAY)
        statuses = {item["task_id"]: item["status"] for item in results}
        self.assertEqual(statuses["plain"], "forbidden")
        self.assertEqual(statuses[task_id], "updated")
        tasks = {task["id"]: task for task in
                 json.loads(path.read_text(encoding="utf-8"))["tasks"]}
        self.assertIn("plain", tasks)  # untouched
        self.assertEqual(tasks[task_id]["when"]["date"], "2026-12-22")

        results = apply_reminder_ops(path, [
            {"op": "cancel", "task_id": task_id},
        ], user="alice", email=email, summary="Cancelled", today=self.TODAY)
        self.assertEqual(results[0]["status"], "cancelled")
        tasks = json.loads(path.read_text(encoding="utf-8"))["tasks"]
        self.assertEqual([task["id"] for task in tasks], ["plain"])


class TriagerParseTest(unittest.TestCase):
    def test_parse_valid_outcome_with_fences(self) -> None:
        text = "```json\n" + json.dumps(outcome(
            category="deadline",
            deadline={"date": "2026-12-18", "kind": "deadline",
                      "action_required": True, "lead_days": 30,
                      "title": "RSVP"},
            notify={"needed": True, "message": "RSVP by Friday"},
        )) + "\n```"
        parsed = parse_outcome(text)
        self.assertEqual(parsed["category"], "deadline")
        self.assertEqual(parsed["deadline"]["lead_days"], 15)  # clamped
        self.assertTrue(parsed["notify"]["needed"])

    def test_invalid_category_or_date_raises(self) -> None:
        with self.assertRaises(TriageError):
            parse_outcome(json.dumps(outcome(category="nonsense")))
        with self.assertRaises(TriageError):
            parse_outcome(json.dumps(outcome(
                deadline={"date": "Friday", "kind": "deadline"})))
        with self.assertRaises(TriageError):
            parse_outcome("not json at all")


class FakeClient:
    def __init__(self, messages: dict[str, dict]) -> None:
        self.messages = messages
        self.profile_history = "100"
        self.history_response: dict = {"history": []}
        self.expired = False
        self.fetch_error = False
        self.missing: set[str] = set()
        self.history_calls = 0
        self.list_calls = 0

    def profile(self) -> dict:
        return {"historyId": self.profile_history, "emailAddress": "alice@example.com"}

    def history(self, start_history_id: str, page_token: str | None = None) -> dict:
        self.history_calls += 1
        if self.expired:
            raise HistoryExpired("expired")
        return self.history_response

    def list_messages(self, query: str = "in:inbox", max_results: int = 50) -> dict:
        self.list_calls += 1
        return {"messages": [{"id": mid} for mid in reversed(list(self.messages))]}

    def get_message(self, message_id: str) -> dict:
        if self.fetch_error:
            raise GmailError("temporary network error")
        if message_id in self.missing:
            raise MessageNotFound("Gmail answered 404: Requested entity was not found.")
        return self.messages[message_id]


class FakeTriager:
    def __init__(self, result) -> None:
        self.result = result
        self.calls: list[tuple] = []

    def triage(self, email, text, existing) -> dict:
        self.calls.append((email, text, existing))
        if callable(self.result):
            return self.result(email, text, existing)
        return self.result


class ServiceTest(unittest.TestCase):
    TODAY = date(2026, 12, 14)

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.schedule_path = self.dir / "task.json"
        self.state = GmailState(self.dir / "state.json")
        self.records = EmailRecords(self.dir / "memory" / "alice" / "email")
        self.queue = EmailQueue(self.dir / "queue.json")
        self.sent: list[str] = []
        self.pushed: list[str] = []
        self.notifier = Notifier(
            self.state,
            lambda text: self.sent.append(text) or True,
            lambda text: self.pushed.append(text),
        )
        self.client = FakeClient({
            "m1": raw_message(mid="m1", thread="t1"),
        })
        self.logs: list[str] = []

    def _service(self, triager, model_interval: float = 0.0) -> EmailService:
        return EmailService(
            client=self.client, state=self.state, records=self.records,
            queue=self.queue, triager=triager, notifier=self.notifier,
            schedule_path=self.schedule_path, user_id="alice",
            model_interval=model_interval, log=self.logs.append,
        )

    def test_first_run_takes_current_history_id_without_backfill(self) -> None:
        triager = FakeTriager(outcome())
        service = self._service(triager)
        self.assertEqual(service.run_once(today=self.TODAY), 0)
        self.assertEqual(self.state.history_id, "100")
        self.assertEqual(triager.calls, [])
        self.assertEqual(self.client.history_calls, 0)

    def test_urgent_email_schedules_reminder_records_and_notifies_once(self) -> None:
        def triage(email, text, existing):
            return outcome(
                category="deadline", summary="Sign-up due Friday",
                deadline={"date": "2026-12-18", "kind": "deadline",
                          "action_required": True, "lead_days": None,
                          "title": "School sign-up"},
                notify={"needed": True, "message": "School sign-up is due Friday"},
            )

        triager = FakeTriager(triage)
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {
            "history": [{"id": "105", "messagesAdded": [
                {"message": {"id": "m1", "labelIds": ["INBOX"]}},
            ]}],
        }
        self.assertEqual(service.run_once(today=self.TODAY), 1)
        self.assertEqual(self.state.history_id, "105")
        self.assertTrue(self.state.is_processed("m1"))
        # Notification comes only from the outcome JSON, once per message id.
        self.assertEqual(self.sent, ["School sign-up is due Friday"])
        self.assertEqual(self.pushed, ["School sign-up is due Friday"])
        tasks = json.loads(self.schedule_path.read_text(encoding="utf-8"))["tasks"]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["when"]["date"], "2026-12-16")  # 2 days before
        self.assertTrue(tasks[0]["push"])
        self.assertEqual(self.records.records()[0]["category"], "deadline")

        # A second poll returning the same history entry does not reprocess.
        self.assertEqual(service.run_once(today=self.TODAY), 0)
        self.assertEqual(len(triager.calls), 1)

    def test_notify_needed_false_sends_nothing_even_with_message_text(self) -> None:
        triager = FakeTriager(outcome(
            category="spam", summary="Promotional email",
            notify={"needed": False, "message": "TEST-NOTIFY"},
        ))
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "108", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        self.assertEqual(service.run_once(today=self.TODAY), 1)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.pushed, [])

    def test_order_is_recorded_in_orders_file(self) -> None:
        triager = FakeTriager(outcome(
            category="order", summary="Order placed",
            order={"merchant": "Bookshop", "items": "One book", "total": "$12",
                   "order_number": "A1", "delivery_date": "2026-12-19"},
        ))
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "101", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(today=self.TODAY)
        orders = self.records.orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders[0]["merchant"], "Bookshop")

    def test_low_confidence_goes_to_quarantine_without_actions(self) -> None:
        triager = FakeTriager(outcome(confidence=0.4, category="deadline",
                                      deadline={"date": "2026-12-20",
                                                "kind": "deadline",
                                                "action_required": True,
                                                "lead_days": None,
                                                "title": "Maybe"}))
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "102", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(today=self.TODAY)
        self.assertEqual(self.records.quarantined()[0]["reason"], "low_confidence")
        self.assertEqual(self.records.records(), [])
        self.assertFalse(self.schedule_path.exists())
        self.assertEqual(self.sent, [])

    def test_otp_is_skipped_before_triage(self) -> None:
        self.client.messages["m2"] = raw_message(
            mid="m2", subject="Your verification code", body="Use 123456 to sign in.")
        triager = FakeTriager(outcome())
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "103", "messagesAdded": [
            {"message": {"id": "m2", "labelIds": ["INBOX"]}}]}]}
        service.run_once(today=self.TODAY)
        self.assertEqual(triager.calls, [])
        self.assertTrue(self.state.is_processed("m2"))
        self.assertEqual(self.state.history_id, "103")

    def test_overdue_deadline_notifies_and_never_schedules_in_past(self) -> None:
        triager = FakeTriager(outcome(
            category="deadline", summary="Payment was due",
            deadline={"date": "2026-12-10", "kind": "deadline",
                      "action_required": True, "lead_days": None,
                      "title": "Payment"},
        ))
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "104", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(today=self.TODAY)
        self.assertFalse(self.schedule_path.exists())
        self.assertEqual(len(self.sent), 1)
        self.assertIn("Overdue", self.sent[0])

    def test_bad_triage_reply_is_quarantined_and_cursor_advances(self) -> None:
        def bad(email, text, existing):
            raise TriageError("no JSON object in the reply")

        service = self._service(FakeTriager(bad))
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "106", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(today=self.TODAY)
        self.assertEqual(self.records.quarantined()[0]["reason"], "triage_error")
        self.assertTrue(self.state.is_processed("m1"))
        self.assertEqual(self.state.history_id, "106")

    def test_expired_history_falls_back_to_inbox_list(self) -> None:
        triager = FakeTriager(outcome(category="informational"))
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.expired = True
        self.client.profile_history = "200"
        service.run_once(today=self.TODAY)
        self.assertEqual(self.client.list_calls, 1)
        self.assertEqual(len(triager.calls), 1)
        self.assertEqual(self.state.history_id, "200")

    def test_fetch_error_leaves_cursor_and_message_for_retry(self) -> None:
        triager = FakeTriager(outcome())
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "107", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        self.client.fetch_error = True
        service.run_once(today=self.TODAY)
        self.assertFalse(self.state.is_processed("m1"))
        self.assertEqual(self.state.history_id, "100")
        self.assertEqual(triager.calls, [])

        self.client.fetch_error = False
        service.run_once(today=self.TODAY)
        self.assertTrue(self.state.is_processed("m1"))
        self.assertEqual(self.state.history_id, "107")
        self.assertEqual(len(triager.calls), 1)

    def test_missing_message_is_skipped_and_cursor_advances(self) -> None:
        """A 404 message is gone for good: drop it, do not stall the poll.

        Regression: a deleted message answered 404 forever, and because the
        fetch handler aborted the batch, the cursor never moved — every new
        message behind the dead one was stuck until a restart re-baselined.
        """
        triager = FakeTriager(outcome())
        service = self._service(triager)
        self.state.set_history_id("100")
        self.client.missing.add("m1")
        self.client.history_response = {"history": [{"id": "108", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        handled = service.run_once(today=self.TODAY)
        self.assertEqual(handled, 0)
        self.assertTrue(self.state.is_processed("m1"))
        self.assertEqual(self.state.history_id, "108")
        self.assertEqual(triager.calls, [])
        self.assertTrue(any("is gone" in line for line in self.logs), self.logs)

        # The next poll must not retry the dead message.
        self.client.missing.clear()
        service.run_once(today=self.TODAY)
        self.assertEqual(self.client.history_calls, 2)
        self.assertEqual(triager.calls, [])
        self.assertFalse(any("cannot fetch m1" in line for line in self.logs), self.logs)

    def test_default_interval_queues_mail_without_a_model_call(self) -> None:
        triager = FakeTriager(outcome())
        service = self._service(triager, model_interval=7200)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "105", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}

        # First poll: regex keeps it, the queue holds it, no model call.
        self.assertEqual(service.run_once(now=1000, today=self.TODAY), 0)
        self.assertEqual(triager.calls, [])
        self.assertTrue(self.state.is_processed("m1"))
        self.assertEqual(self.state.history_id, "105")
        self.assertEqual(len(self.queue), 1)
        self.assertEqual(self.queue.items()[0]["text"], "Please sign up by Friday.")

        # Another poll inside the 2-hour window still does not call the model.
        self.assertEqual(service.run_once(now=1300, today=self.TODAY), 0)
        self.assertEqual(triager.calls, [])
        self.assertEqual(len(self.queue), 1)

        # The interval has passed: the model drains the queue.
        self.assertEqual(service.run_once(now=1000 + 7200, today=self.TODAY), 1)
        self.assertEqual(len(triager.calls), 1)
        self.assertEqual(len(self.queue), 0)
        self.assertEqual(self.records.records()[0]["message_id"], "m1")

    def test_queued_mail_survives_a_restart(self) -> None:
        triager = FakeTriager(outcome())
        service = self._service(triager, model_interval=7200)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "105", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(now=1000, today=self.TODAY)
        self.assertEqual(len(self.queue), 1)

        state = GmailState(self.dir / "state.json")
        queue = EmailQueue(self.dir / "queue.json")
        triager2 = FakeTriager(outcome())
        service2 = EmailService(
            client=self.client, state=state, records=self.records,
            queue=queue, triager=triager2, notifier=self.notifier,
            schedule_path=self.schedule_path, user_id="alice",
            model_interval=7200, log=self.logs.append,
        )
        self.assertEqual(service2.run_once(now=1000 + 7200,
                                           today=self.TODAY), 1)
        self.assertEqual(len(triager2.calls), 1)
        self.assertEqual(len(queue), 0)

    def test_empty_queue_tick_marks_time_without_a_model_call(self) -> None:
        triager = FakeTriager(outcome())
        service = self._service(triager, model_interval=7200)
        self.state.set_history_id("100")
        self.client.history_response = {"history": []}
        self.assertEqual(service.run_once(now=1000, today=self.TODAY), 0)
        self.assertEqual(service.run_once(now=1000 + 7200,
                                           today=self.TODAY), 0)
        self.assertEqual(triager.calls, [])
        self.assertEqual(self.state.last_model_run, 1000 + 7200)

    def test_triage_error_removes_mail_from_queue_and_quarantines(self) -> None:
        def bad(email, text, existing):
            raise TriageError("no JSON object in the reply")

        service = self._service(FakeTriager(bad), model_interval=7200)
        self.state.set_history_id("100")
        self.client.history_response = {"history": [{"id": "106", "messagesAdded": [
            {"message": {"id": "m1", "labelIds": ["INBOX"]}}]}]}
        service.run_once(now=1000, today=self.TODAY)
        self.assertEqual(len(self.queue), 1)
        service.run_once(now=1000 + 7200, today=self.TODAY)
        self.assertEqual(len(self.queue), 0)
        self.assertEqual(self.records.quarantined()[0]["reason"], "triage_error")

    def test_notifier_queues_when_chat_busy_and_flushes_later(self) -> None:
        self.state.set_history_id("100")
        allow = {"ok": False}
        sent: list[str] = []

        def send(text: str) -> bool:
            if not allow["ok"]:
                return False
            sent.append(text)
            return True

        notifier = Notifier(self.state, send, lambda text: None)
        self.assertEqual(notifier.notify("k1", "Hello"), "queued")
        self.assertEqual(notifier.notify("k1", "Hello"), "queued")  # deduped pending
        allow["ok"] = True
        notifier.flush()
        self.assertEqual(sent, ["Hello"])
        self.assertEqual(self.state.pending(), [])
        self.assertEqual(notifier.notify("k1", "Hello"), "deduped")


class TokenStoreTest(unittest.TestCase):
    def test_save_load_refresh_and_permissions(self) -> None:
        path = Path(tempfile.mkdtemp()) / "gmail.json"
        client = Client("id", "secret", "https://example.com/gmail/google")
        calls: list[str] = []

        def fake_refresh(client, refresh_token):
            calls.append(refresh_token)
            return {"access_token": "fresh", "expires_in": 3600}

        store = GmailTokenStore(path, client=client, refresh_fn=fake_refresh)
        self.assertFalse(store.connected())
        store.save({"access_token": "a1", "refresh_token": "r1",
                    "expires_in": 3600}, email="alice@example.com")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        reloaded = GmailTokenStore(path, client=client, refresh_fn=fake_refresh)
        self.assertTrue(reloaded.connected())
        self.assertEqual(reloaded.email(), "alice@example.com")
        self.assertEqual(reloaded.access_token(), "a1")
        # An expired access token is refreshed and saved; the refresh token stays.
        self.assertEqual(reloaded.access_token(now=__import__("time").time() + 7200),
                         "fresh")
        self.assertEqual(calls, ["r1"])
        self.assertEqual(reloaded.access_token(), "fresh")


if __name__ == "__main__":
    unittest.main()
