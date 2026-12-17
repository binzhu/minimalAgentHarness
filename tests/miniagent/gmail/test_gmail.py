"""Gmail integration: text cleaning, prefilter, state, records, reminders, flow.

Run with:

    python3 -m unittest tests.miniagent.gmail.test_gmail -v
"""

from __future__ import annotations

import base64
import copy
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
from miniagent.agent.tools import Toolbox
from miniagent.config import (
    ConfigError,
    GmailAttachmentSettings,
    GmailSearchSettings,
    GmailSettings,
    load_server_config,
)
from miniagent.gmail.attachments import (
    content_disposition,
    decode_attachment,
    find_attachment,
    list_attachments,
    read_attachment,
    safe_mime,
    save_attachment,
)
from miniagent.gmail.search import search_mail
from miniagent.gmail.service import EmailService, Notifier
from miniagent.gmail.state import GmailState
from miniagent.gmail.tools import bind_gmail_tools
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


class SearchFakeClient:
    def __init__(self, messages: dict[str, dict], ids: list[str],
                 missing: tuple[str, ...] = ()) -> None:
        self.messages = messages
        self.ids = ids
        self.missing = set(missing)
        self.query = None
        self.max_results = None
        self.attachment_data: dict[tuple[str, str], bytes] = {}
        self.attachment_calls: list[tuple[str, str]] = []

    def list_messages(self, query: str = "in:inbox",
                      max_results: int = 50) -> dict:
        self.query = query
        self.max_results = max_results
        if not self.ids:
            return {}
        return {"messages": [{"id": mid} for mid in self.ids]}

    def get_message(self, message_id: str) -> dict:
        if message_id in self.missing:
            raise MessageNotFound("gone")
        return self.messages[message_id]

    def get_attachment(self, message_id: str, attachment_id: str) -> dict:
        key = (message_id, attachment_id)
        self.attachment_calls.append(key)
        if key not in self.attachment_data:
            raise GmailError("attachment missing")
        return encoded(self.attachment_data[key])


def html_message(mid: str, body: str) -> dict:
    message = raw_message(mid=mid, body="")
    message["payload"]["mimeType"] = "text/html"
    data = base64.urlsafe_b64encode(body.encode()).decode().rstrip("=")
    message["payload"]["body"] = {"data": data}
    return message


def attachment_message(mid: str, attachments: list[dict]) -> dict:
    """A multipart message with one or more downloadable parts."""
    message = raw_message(mid=mid)
    text = message["payload"]
    parts = [text]
    for item in attachments:
        parts.append({
            "mimeType": item.get("mime", "application/pdf"),
            "filename": item.get("filename", "file.pdf"),
            "body": {
                "attachmentId": item["attachment_id"],
                "size": item.get("size", 3),
            },
        })
    message["payload"] = {
        "mimeType": "multipart/mixed",
        "headers": text["headers"],
        "parts": parts,
    }
    return message


def encoded(data: bytes) -> dict:
    return {"data": base64.urlsafe_b64encode(data).decode().rstrip("=")}


class SearchTest(unittest.TestCase):
    def test_search_formats_cleans_and_skips_missing(self) -> None:
        client = SearchFakeClient({
            "m1": raw_message(mid="m1", subject="Sign-up due Friday"),
            "m2": html_message(
                "m2", "<p>Hello <b>there</b></p><p>See you.</p>"
                      "<blockquote>old quoted text</blockquote>"),
        }, ids=["m1", "gone", "m2"], missing=("gone",))
        out = search_mail(client, "  from:school  ", max_results=5,
                          body_chars=200)
        self.assertEqual(client.query, "from:school")
        self.assertEqual(client.max_results, 5)
        self.assertIn("3 message(s) for \"from:school\":", out)
        self.assertIn("[1]", out)
        self.assertIn("School <school@example.com>", out)
        self.assertIn("Sign-up due Friday", out)
        self.assertIn("id: m1", out)
        self.assertIn("Please sign up by Friday.", out)
        self.assertIn("[2]", out)
        self.assertIn("Hello there", out)
        self.assertNotIn("<p>", out)
        self.assertNotIn("[3]", out)
        self.assertNotIn("limit", out)

    def test_search_reports_limit(self) -> None:
        client = SearchFakeClient(
            {"m1": raw_message(mid="m1"), "m2": raw_message(mid="m2")},
            ids=["m1", "m2"])
        out = search_mail(client, "in:inbox", max_results=2, body_chars=100)
        self.assertIn("limit 2 reached", out)

    def test_search_no_match_and_empty_query(self) -> None:
        client = SearchFakeClient({}, ids=[])
        self.assertIn("No messages match", search_mail(client, "nothing"))
        with self.assertRaises(ValueError):
            search_mail(client, "   ")

    def test_search_body_excerpt_is_capped(self) -> None:
        long_body = "word " * 80
        client = SearchFakeClient(
            {"m1": raw_message(mid="m1", body=long_body)}, ids=["m1"])
        out = search_mail(client, "q", max_results=1, body_chars=40)
        self.assertIn("[... cut ...]", out)

    def test_search_mentions_attachments(self) -> None:
        message = attachment_message("m1", [{
            "attachment_id": "ATT1", "filename": "invoice.pdf",
            "mime": "application/pdf", "size": 2048}])
        client = SearchFakeClient({"m1": message}, ids=["m1"])
        out = search_mail(client, "q", max_results=1, body_chars=100)
        self.assertIn("attachments: invoice.pdf (2 KB)", out)
        self.assertIn("gmail_attachment", out)


class GmailToolTest(unittest.TestCase):
    class Accounts:
        def __init__(self, connected: bool = True) -> None:
            self.is_connected = connected

        def connected(self, user_id: str) -> bool:
            self.user_id = user_id
            return self.is_connected

        def store(self, user_id: str):
            raise AssertionError("store should not be called with a factory")

    def _box(self, accounts, client, *, allowed=None, max_mb: int = 1,
             dir_path: Path | None = None) -> Toolbox:
        self.dir = dir_path or Path(tempfile.mkdtemp())
        box = Toolbox(Path(tempfile.mkdtemp()))
        bind_gmail_tools(
            box, accounts, user_id="alice",
            settings=GmailSettings(
                search=GmailSearchSettings(max_results=2, body_chars=100),
                attachment=GmailAttachmentSettings(max_mb=max_mb)),
            attachments_dir=self.dir,
            allowed=allowed,
            client_factory=lambda user_id: client,
        )
        return box

    def test_tool_registered_and_caps_results(self) -> None:
        client = SearchFakeClient(
            {"m1": raw_message(mid="m1"), "m2": raw_message(mid="m2")},
            ids=["m1", "m2"])
        box = self._box(self.Accounts(), client)
        self.assertIsNotNone(box.get("gmail_search"))
        out = box.call("gmail_search", json.dumps(
            {"query": "subject:Sign-up", "max_results": 99}))
        self.assertEqual(client.query, "subject:Sign-up")
        self.assertEqual(client.max_results, 2)
        self.assertIn("limit 2 reached", out)

    def test_not_connected_gives_clear_error(self) -> None:
        box = self._box(self.Accounts(connected=False), None)
        out = box.call("gmail_search", json.dumps({"query": "q"}))
        self.assertTrue(out.startswith("ERROR: Gmail is not connected"))

    def test_empty_query_is_a_tool_error(self) -> None:
        client = SearchFakeClient({}, ids=[])
        box = self._box(self.Accounts(), client)
        out = box.call("gmail_search", json.dumps({"query": "  "}))
        self.assertTrue(out.startswith("ERROR: query must not be empty"))

    def test_attachment_tool_lists_and_downloads(self) -> None:
        message = attachment_message("m1", [{
            "attachment_id": "ATT1", "filename": "invoice.pdf",
            "mime": "application/pdf", "size": 4}])
        client = SearchFakeClient({"m1": message}, ids=[])
        client.attachment_data[("m1", "ATT1")] = b"PDF!"
        box = self._box(self.Accounts(), client)
        self.assertIsNotNone(box.get("gmail_attachment"))
        listing = box.call("gmail_attachment",
                           json.dumps({"message_id": "m1"}))
        self.assertIn("invoice.pdf", listing)
        self.assertIn("ATT1", listing)
        out = box.call("gmail_attachment", json.dumps(
            {"message_id": "m1", "attachment_id": "ATT1"}))
        self.assertIn("Downloaded", out)
        key = out.split("/gmail/attachment/")[1].split(")")[0]
        self.assertIn(f"[invoice.pdf](/gmail/attachment/{key})", out)
        saved = read_attachment(self.dir, key)
        self.assertIsNotNone(saved)
        path, name, mime = saved
        self.assertEqual(path.read_bytes(), b"PDF!")
        self.assertEqual(name, "invoice.pdf")
        self.assertEqual(mime, "application/pdf")

    def test_attachment_download_tolerates_new_gmail_ids(self) -> None:
        message = attachment_message("m1", [{
            "attachment_id": "ATT1", "filename": "invoice.pdf",
            "mime": "application/pdf", "size": 4}])
        client = RotatingIdClient({"m1": message}, ids=[])
        client.attachment_data[("m1", "ATT1")] = b"PDF!"
        box = self._box(self.Accounts(), client)
        listing = box.call("gmail_attachment", json.dumps({"message_id": "m1"}))
        self.assertIn("ATT1-v1", listing)
        # Second fetch gives ATT1-v2; the id from the listing is ATT1-v1.
        out = box.call("gmail_attachment", json.dumps(
            {"message_id": "m1", "attachment_id": "ATT1-v1"}))
        self.assertIn("Downloaded", out)
        self.assertEqual(client.attachment_calls, [("m1", "ATT1-v2")])
        key = out.split("/gmail/attachment/")[1].split(")")[0]
        saved = read_attachment(self.dir, key)
        self.assertIsNotNone(saved)
        path, name, mime = saved
        self.assertEqual(path.read_bytes(), b"PDF!")
        self.assertEqual(name, "invoice.pdf")
        self.assertEqual(mime, "application/pdf")

    def test_attachment_too_large_and_unknown_id(self) -> None:
        message = attachment_message("m1", [{
            "attachment_id": "ATT1", "filename": "big.pdf",
            "mime": "application/pdf", "size": 5 * 1024 * 1024}])
        client = SearchFakeClient({"m1": message}, ids=[])
        box = self._box(self.Accounts(), client, max_mb=1)
        out = box.call("gmail_attachment", json.dumps(
            {"message_id": "m1", "attachment_id": "ATT1"}))
        self.assertTrue(out.startswith("ERROR:"))
        self.assertIn("max_mb", out)
        self.assertEqual(client.attachment_calls, [])
        out = box.call("gmail_attachment", json.dumps(
            {"message_id": "m1", "attachment_id": "NOPE"}))
        self.assertTrue(out.startswith("ERROR: Message m1 has no attachment"))

    def test_attachment_not_connected_and_allowed_filter(self) -> None:
        box = self._box(self.Accounts(connected=False), None)
        out = box.call("gmail_attachment", json.dumps({"message_id": "m1"}))
        self.assertTrue(out.startswith("ERROR: Gmail is not connected"))
        client = SearchFakeClient({}, ids=[])
        box = self._box(self.Accounts(), client,
                        allowed=frozenset({"gmail_search"}))
        self.assertIsNone(box.get("gmail_attachment"))
        self.assertIsNotNone(box.get("gmail_search"))


class RotatingIdClient(SearchFakeClient):
    """Gmail-like fake: each message fetch gives new attachment ids."""

    def __init__(self, messages, ids):
        super().__init__(messages, ids)
        self.fetches = 0

    def get_message(self, message_id: str) -> dict:
        self.fetches += 1
        message = copy.deepcopy(super().get_message(message_id))
        for part in message["payload"]["parts"]:
            body = part.get("body") or {}
            if isinstance(body, dict) and body.get("attachmentId"):
                body["attachmentId"] = f"{body['attachmentId']}-v{self.fetches}"
        return message

    def get_attachment(self, message_id: str, attachment_id: str) -> dict:
        self.attachment_calls.append((message_id, attachment_id))
        base_id = attachment_id.rsplit("-v", 1)[0]
        key = (message_id, base_id)
        if key not in self.attachment_data:
            raise GmailError("attachment missing")
        return encoded(self.attachment_data[key])


class AttachmentTest(unittest.TestCase):
    def test_list_attachments_reads_nested_parts(self) -> None:
        message = attachment_message("m1", [])
        message["payload"]["parts"].append({
            "mimeType": "multipart/related",
            "parts": [{
                "mimeType": "image/jpeg",
                "headers": [{"name": "Content-Disposition",
                             "value": 'inline; filename="photo.jpg"'}],
                "body": {"attachmentId": "ATT2", "size": 4096},
            }],
        })
        message["payload"]["parts"].append({
            "mimeType": "application/pdf",
            "filename": "invoice.pdf",
            "body": {"attachmentId": "ATT1", "size": 2048},
        })
        notes = list_attachments(message)
        self.assertEqual([n.attachment_id for n in notes], ["ATT2", "ATT1"])
        self.assertEqual(notes[0].filename, "photo.jpg")
        self.assertEqual(notes[0].mime, "image/jpeg")
        self.assertEqual(notes[1].filename, "invoice.pdf")
        self.assertIs(find_attachment(notes, "ATT1"), notes[1])
        self.assertIsNone(find_attachment(notes, "missing"))

    def test_decode_attachment_validates_data(self) -> None:
        self.assertEqual(decode_attachment(encoded(b"hello")), b"hello")
        with self.assertRaises(ValueError):
            decode_attachment({})
        with self.assertRaises(ValueError):
            decode_attachment({"data": "not base64!!"})

    def test_save_and_read_attachment_safely(self) -> None:
        directory = Path(tempfile.mkdtemp())
        info = list_attachments(attachment_message("m1", [{
            "attachment_id": "ATT1", "filename": "../../secret.pdf",
            "mime": "application/pdf", "size": 3}]))[0]
        saved = save_attachment(directory, "m1", info, b"abc")
        self.assertEqual(saved.filename, "secret.pdf")
        self.assertEqual(saved.path.parent, directory)
        again = save_attachment(directory, "m1", info, b"abcd")
        self.assertEqual(again.path, saved.path)
        entry = read_attachment(directory, saved.key)
        self.assertIsNotNone(entry)
        path, name, mime = entry
        self.assertEqual(path.read_bytes(), b"abcd")
        self.assertEqual(name, "secret.pdf")
        self.assertEqual(mime, "application/pdf")
        self.assertIsNone(read_attachment(directory, "../x"))
        self.assertIsNone(read_attachment(directory, "0" * 24))

    def test_headers_are_sanitised(self) -> None:
        header = content_disposition('bad"\r\nname.pdf')
        self.assertNotIn("\r", header)
        self.assertNotIn("\n", header)
        self.assertIn("filename*=UTF-8''", header)
        self.assertEqual(safe_mime("text/plain\r\nX: y"),
                         "application/octet-stream")
        self.assertEqual(safe_mime("application/pdf"), "application/pdf")


class SearchConfigTest(unittest.TestCase):
    def test_gmail_search_settings_parse_and_validate(self) -> None:
        path = Path(tempfile.mkdtemp()) / "server.json"
        path.write_text(json.dumps({"gmail": {"search": {
            "max_results": 3, "body_chars": 200}}}))
        cfg = load_server_config(path)
        self.assertEqual(cfg.gmail.search.max_results, 3)
        self.assertEqual(cfg.gmail.search.body_chars, 200)
        path.write_text(json.dumps({"gmail": {}}))
        cfg = load_server_config(path)
        self.assertEqual(cfg.gmail.search.max_results, 10)
        self.assertEqual(cfg.gmail.search.body_chars, 400)
        path.write_text(json.dumps({"gmail": {"search": {"max_results": 0}}}))
        with self.assertRaises(ConfigError):
            load_server_config(path)

    def test_gmail_attachment_settings_parse_and_validate(self) -> None:
        path = Path(tempfile.mkdtemp()) / "server.json"
        path.write_text(json.dumps({"gmail": {"attachment":
                                         {"max_mb": 25}}}))
        self.assertEqual(load_server_config(path).gmail.attachment.max_mb, 25)
        path.write_text(json.dumps({"gmail": {}}))
        self.assertEqual(load_server_config(path).gmail.attachment.max_mb, 10)
        path.write_text(json.dumps({"gmail": {"attachment": {"max_mb": 0}}}))
        with self.assertRaises(ConfigError):
            load_server_config(path)


if __name__ == "__main__":
    unittest.main()
