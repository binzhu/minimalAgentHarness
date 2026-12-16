"""The email service: poll Gmail cheaply, queue mail, and triage in batches.

One thread, one mailbox. A poll does this, in order:

1. retry any notification that could not be delivered last time (chat busy),
2. on the first run ever, take the mailbox's current historyId as the starting
   point — no backfill of old mail,
3. ask Gmail's history for messages added to INBOX since the cursor (falling
   back to `messages.list` when the cursor has expired),
4. for each message not already processed: fetch it, skip one-time codes and
   ads with regexes, clean the body, and append the rest to the durable queue,
5. save the new historyId only after every message in the batch is recorded in
   `processed`.

The model pass runs on its own slower interval (default 2 hours): it drains
queued mail one message at a time through the triager sub-agent, and applies
an outcome in Python: records, orders, reminders, notifications, quarantine.
So a new mail every 5 minutes does not call the model every 5 minutes. A
triage failure quarantines that one message and does not block the queue.
"""

from __future__ import annotations

import threading
import time
from datetime import date
from pathlib import Path
from typing import Any, Callable

from .. import schedule
from ..config import USERS_DATA_ROOT
from .api import GmailError, HistoryExpired, MessageNotFound
from .auth import RefreshRejected
from .clean import clean_text
from .message import Email, parse_message
from .prefilter import skip_reason
from .queue import EmailQueue, email_from, entry_for
from .records import EmailRecords
from .reminders import apply_deadline, apply_reminder_ops
from .state import GmailState
from .triage import CONFIDENCE_MIN, TriageError

DEFAULT_INTERVAL = 300.0
DEFAULT_MODEL_INTERVAL = 7200.0

# Labels that mean this message is not incoming mail to handle. SENT is not
# here: a message sent to the same mailbox has both INBOX and SENT, and the
# INBOX check already excludes mail sent to anyone else.
_SKIP_LABELS = {"SPAM", "TRASH", "DRAFT"}


def wanted_labels(labels: Any) -> bool:
    """Is this a message in the inbox (and not draft, spam or trash)?"""
    if labels is None:
        return True  # history entries may omit labels; the message check follows
    names = {str(label) for label in labels}
    if "INBOX" not in names:
        return False
    return not (names & _SKIP_LABELS)


class Notifier:
    """Deliver a short message to the user's chat, at most once per key.

    The triager's outcome JSON and the Python overdue path both go through
    here. `send(text)` returns True when the message landed in the chat;
    False (busy or refused) stores it as pending for the next poll.
    `push(text)` is called only after `send` succeeded, when a phone should
    ring too.
    """

    def __init__(self, state: GmailState, send: Callable[[str], bool],
                 push: Callable[[str], None] | None = None) -> None:
        self.state = state
        self._send = send
        self._push = push

    def was_notified(self, key: str) -> bool:
        return self.state.was_notified(key)

    def notify(self, key: str, text: str) -> str:
        message = (text or "").strip()
        if not message:
            return "empty"
        if self.state.was_notified(key):
            return "deduped"
        if self._send(message):
            self.state.mark_notified(key)
            if self._push is not None:
                self._push(message)
            return "sent"
        self.state.add_pending(key, message)
        return "queued"

    def flush(self) -> None:
        """Retry pending notifications; leave the ones still blocked in place."""
        for item in self.state.pending():
            key = str(item.get("key") or "")
            text = str(item.get("text") or "")
            if not key or not text:
                self.state.remove_pending(key)
                continue
            if self.state.was_notified(key):
                self.state.remove_pending(key)
                continue
            if self._send(text):
                self.state.mark_notified(key)
                if self._push is not None:
                    self._push(text)


class EmailService:
    """The Gmail poller. Built once by the server; off without a token."""

    def __init__(self, *, client: Any, state: GmailState,
                 records: EmailRecords, queue: EmailQueue, triager: Any,
                 notifier: Notifier,
                 schedule_path: Path | str, user_id: str,
                 interval: float = DEFAULT_INTERVAL,
                 model_interval: float = DEFAULT_MODEL_INTERVAL,
                 log: Callable[[str], None] | None = None,
                 on_auth_error: Callable[[], None] | None = None,
                 activity: Any | None = None) -> None:
        self.client = client
        self.state = state
        self.records = records
        self.queue = queue
        self.triager = triager
        self.notifier = notifier
        self.schedule_path = Path(schedule_path)
        self.user_id = user_id
        self.interval = interval
        self.model_interval = model_interval
        self.log = log or (lambda message: print(message, flush=True))
        self.on_auth_error = on_auth_error
        self.activity = activity
        self._quiet_logged = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    # -- lifecycle ---------------------------------------------------------- #

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="gmail",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except RefreshRejected as exc:
                self.log(f"gmail: access refused: {exc}")
                if self.on_auth_error is not None:
                    self.on_auth_error()
            except Exception as exc:  # noqa: BLE001 - the poller must outlive a bad tick
                self.log(f"gmail: poll failed: {type(exc).__name__}: {exc}")
            if self._stop.wait(self.interval):
                break

    # -- one poll ----------------------------------------------------------- #

    def run_once(self, now: float | None = None,
                 today: date | None = None) -> int:
        """One poll, then a model pass when its interval is due.

        Returns how many queued messages the model pass triaged this call.
        """
        now = time.time() if now is None else now
        today = today or date.fromtimestamp(now)
        with self._lock:
            self.notifier.flush()
            if not self.state.history_id:
                self._baseline()
            else:
                try:
                    message_ids, cursor = self._collect()
                except HistoryExpired:
                    self._fallback(today)
                    return self._maybe_triage(now, today)
                except GmailError as exc:
                    self.log(f"gmail: cannot read history: {exc}")
                    return self._maybe_triage(now, today)

                aborted = False
                for message_id in message_ids:
                    if self.state.is_processed(message_id):
                        continue
                    try:
                        self._intake(message_id, today)
                    except MessageNotFound as exc:
                        # The message is gone for good (deleted, trashed, or
                        # expired): dropping it and moving on lets the cursor
                        # advance past it, instead of retrying a dead message
                        # forever and stalling every message behind it.
                        self.log(f"gmail: message {message_id} is gone, skipping: {exc}")
                        self.state.mark_processed(message_id)
                        continue
                    except GmailError as exc:
                        # A transient fetch failure: leave this message unprocessed
                        # and do not move the cursor, so the next poll retries it
                        # (already-processed messages are skipped by id).
                        self.log(f"gmail: cannot fetch {message_id}: {exc}")
                        aborted = True
                        break
                if (cursor and not aborted
                        and self._newer(cursor, self.state.history_id)):
                    self.state.set_history_id(cursor)
            return self._maybe_triage(now, today)

    def _baseline(self) -> int:
        """First run: start from the mailbox's current historyId (no backfill)."""
        profile = self.client.profile()
        cursor = str(profile.get("historyId") or "").strip()
        if not cursor:
            self.log("gmail: profile returned no historyId; will retry")
            return 0
        self.state.set_history_id(cursor)
        address = profile.get("emailAddress") or "unknown"
        self.log(f"gmail: listening to {address} from historyId {cursor} "
                 f"(no backfill)")
        return 0

    def _collect(self) -> tuple[list[str], str | None]:
        start = str(self.state.history_id or "")
        cursor = start
        message_ids: list[str] = []
        seen: set[str] = set()
        page: str | None = None
        while True:
            payload = self.client.history(start, page_token=page)
            for record in payload.get("history") or []:
                if not isinstance(record, dict):
                    continue
                record_id = str(record.get("id") or "").strip()
                if record_id and self._newer(record_id, cursor):
                    cursor = record_id
                for added in record.get("messagesAdded") or []:
                    message = (added or {}).get("message") or {}
                    message_id = str(message.get("id") or "").strip()
                    if not message_id or message_id in seen:
                        continue
                    if not wanted_labels(message.get("labelIds")):
                        continue
                    seen.add(message_id)
                    message_ids.append(message_id)
            page = str(payload.get("nextPageToken") or "").strip() or None
            if not page:
                break
        return message_ids, cursor

    def _fallback(self, today: date) -> int:
        """The cursor expired (about seven days): list the inbox and dedupe."""
        self.log("gmail: history cursor expired; falling back to the inbox list")
        payload = self.client.list_messages("in:inbox", 50)
        ids = [str(item.get("id")) for item in payload.get("messages") or []
               if isinstance(item, dict) and item.get("id")]
        handled = 0
        aborted = False
        for message_id in reversed(ids):  # newest first -> handle oldest first
            if self.state.is_processed(message_id):
                continue
            try:
                if self._intake(message_id, today):
                    handled += 1
            except GmailError as exc:
                self.log(f"gmail: cannot fetch {message_id}: {exc}")
                aborted = True
                break
        if aborted:
            # Keep the old cursor so the next poll comes back to this list.
            return handled
        try:
            cursor = str(self.client.profile().get("historyId") or "").strip()
        except GmailError as exc:
            self.log(f"gmail: could not refresh the cursor after fallback: {exc}")
            cursor = ""
        if cursor:
            self.state.set_history_id(cursor)
        return handled

    @staticmethod
    def _newer(candidate: str, current: str | None) -> bool:
        try:
            return int(candidate) > int(current or "0")
        except ValueError:
            return str(candidate) > str(current or "")

    # -- one polled message ------------------------------------------------- #

    def _intake(self, message_id: str, today: date) -> bool:
        """Fetch, skip noise with regexes, and queue the rest for the model."""
        raw = self.client.get_message(message_id)  # GmailError -> retry next poll
        try:
            email = parse_message(raw)
        except Exception as exc:  # noqa: BLE001 - a bad message, not the batch
            self.log(f"gmail: cannot parse {message_id}: "
                     f"{type(exc).__name__}: {exc}")
            self.records.quarantine({
                "reason": "parse_error", "message_id": message_id,
                "error": f"{type(exc).__name__}: {exc}",
            })
            self.state.mark_processed(message_id)
            return False

        if not wanted_labels(email.labels):
            self.state.mark_processed(message_id)
            return False

        text = clean_text(email.body, is_html=email.is_html)
        reason = skip_reason(email.subject, text, email.headers)
        if reason:
            # Never log the body or any code: the reason is the whole record.
            self.log(f"gmail: skipped {message_id} ({reason})")
            self.state.mark_processed(message_id)
            return False

        added = self.queue.add(entry_for(email, text))
        self.state.mark_processed(message_id)
        if added:
            self.log(f"gmail: queued {message_id} for triage "
                     f"({len(self.queue)} waiting)")
        return added

    # -- model pass --------------------------------------------------------- #

    def _maybe_triage(self, now: float, today: date) -> int:
        """Run one model pass when `model_interval` has passed.

        The first poll starts the clock instead of calling the model at once.
        A passed interval with an empty queue marks the tick without a call.
        """
        last = self.state.last_model_run
        if self.model_interval <= 0:
            due = True
        elif last is None:
            self.state.set_last_model_run(now)
            due = False
        else:
            due = (now - last) >= self.model_interval
        if not due:
            return 0
        if self.activity is not None and not self.activity.is_quiet(now):
            if not self._quiet_logged:
                self._quiet_logged = True
                self.log("gmail: model triage delayed until chat is quiet")
            return 0
        self._quiet_logged = False
        handled = self._triage_queue(today)
        if self.model_interval > 0 and not self.queue.items():
            self.state.set_last_model_run(now)
        return handled

    def _triage_queue(self, today: date) -> int:
        queued = self.queue.items()
        if not queued:
            return 0
        self.log(f"gmail: model triage over {len(queued)} queued mail(s)")
        handled = 0
        for entry in queued:
            if self.activity is not None and not self.activity.is_quiet():
                self.log("gmail: model triage paused (chat turn started)")
                break
            message_id = str(entry.get("message_id") or "")
            try:
                if self._triage_entry(entry, today):
                    handled += 1
            finally:
                self.queue.remove(message_id)
        return handled

    def _triage_entry(self, entry: dict[str, Any], today: date) -> bool:
        """Run the triager on one queued message and apply its outcome."""
        email = email_from(entry)
        text = str(entry.get("text") or "")
        message_id = email.id
        try:
            existing = schedule.tasks_for_thread(self.schedule_path,
                                                 email.thread_id,
                                                 user=self.user_id)
        except schedule.ScheduleError as exc:
            self.log(f"gmail: cannot read reminders for {message_id}: {exc}")
            existing = []

        try:
            outcome = self.triager.triage(email, text, existing)
        except TriageError as exc:
            self.log(f"gmail: quarantined {message_id} (triage: {exc})")
            self.records.quarantine({
                "reason": "triage_error", "error": str(exc),
                "message_id": email.id, "thread_id": email.thread_id,
                "from": email.sender, "subject": email.subject,
            })
            return False
        except Exception as exc:  # noqa: BLE001 - one bad message, not the batch
            self.log(f"gmail: triage failed for {message_id}: "
                     f"{type(exc).__name__}: {exc}")
            self.records.quarantine({
                "reason": "triage_failed",
                "error": f"{type(exc).__name__}: {exc}",
                "message_id": email.id, "thread_id": email.thread_id,
                "from": email.sender, "subject": email.subject,
            })
            return False

        try:
            self._apply(outcome, email, text, today)
        except Exception as exc:  # noqa: BLE001 - record it, do not retry forever
            self.log(f"gmail: could not apply outcome for {message_id}: "
                     f"{type(exc).__name__}: {exc}")
            self.records.quarantine({
                "reason": "apply_error",
                "error": f"{type(exc).__name__}: {exc}",
                "message_id": email.id, "thread_id": email.thread_id,
                "from": email.sender, "subject": email.subject,
                "summary": outcome.get("summary") or "",
            })
        return True

    # -- outcome ------------------------------------------------------------ #

    def _apply(self, outcome: dict[str, Any], email: Email, text: str,
               today: date) -> None:
        confidence = float(outcome.get("confidence") or 0.0)
        category = str(outcome.get("category") or "other")
        summary = str(outcome.get("summary") or "").strip()
        if confidence < CONFIDENCE_MIN:
            self.records.quarantine({
                "reason": "low_confidence",
                "message_id": email.id, "thread_id": email.thread_id,
                "from": email.sender, "subject": email.subject,
                "date": email.date.isoformat() if email.date else None,
                "category": category, "confidence": confidence,
                "summary": summary,
            })
            self.log(f"gmail: quarantined {email.id} "
                     f"(confidence {confidence:.2f})")
            return

        actions: list[dict[str, Any]] = []
        deadline = outcome.get("deadline")
        overdue = False
        if deadline:
            due = date.fromisoformat(deadline["date"])
            overdue = due < today

        order = outcome.get("order")
        if order:
            self.records.order({
                "message_id": email.id, "thread_id": email.thread_id,
                "from": email.sender, "subject": email.subject,
                "date": email.date.isoformat() if email.date else None,
                **order,
            })
            actions.append({"action": "order"})

        if deadline and not overdue:
            result = apply_deadline(
                self.schedule_path, user=self.user_id, email=email,
                deadline=deadline, summary=summary, today=today,
            )
            actions.append({"action": "reminder", **result})
            if result.get("status") == "scheduled":
                self.log(f"gmail: reminder {result['task_id']} scheduled for "
                         f"{result['date']} ({email.id})")

        if overdue:
            actions.append({"action": "overdue", "due": deadline["date"]})
            self.notifier.notify(email.id, self._overdue_text(
                email, deadline.get("title") or summary, deadline["date"]))

        ops = outcome.get("reminders") or []
        if ops:
            results = apply_reminder_ops(
                self.schedule_path, ops, user=self.user_id, email=email,
                summary=summary, today=today,
            )
            for result in results:
                actions.append({"action": "reminder_op", **result})
                if result.get("status") == "overdue":
                    self.notifier.notify(email.id, self._overdue_text(
                        email, summary, str(result.get("due") or "")))
                else:
                    self.log(f"gmail: reminder {result.get('op', '?')} "
                             f"{result.get('task_id', '?')} -> "
                             f"{result.get('status', '?')}")

        notify = outcome.get("notify") or {}
        if notify.get("needed"):
            message = (notify.get("message") or "").strip() or self._notify_text(
                email, deadline, summary)
            status = self.notifier.notify(email.id, message)
            actions.append({"action": "notify", "status": status})

        self.records.record({
            "message_id": email.id, "thread_id": email.thread_id,
            "from": email.sender, "subject": email.subject,
            "date": email.date.isoformat() if email.date else None,
            "category": category, "confidence": confidence,
            "summary": summary, "actions": actions,
        })

    @staticmethod
    def _overdue_text(email: Email, title: str, due: str) -> str:
        label = title if title else f'"{email.subject}"'
        return (f"Overdue: {label} was due on {due}. "
                f"From {email.sender}, subject \"{email.subject}\".")

    @staticmethod
    def _notify_text(email: Email, deadline: dict[str, Any] | None,
                     summary: str) -> str:
        if deadline:
            title = deadline.get("title") or email.subject
            return f"{title} — due {deadline['date']}. {summary}".strip()
        return f"{email.subject}: {summary}".strip()


def build_default_records(user_id: str, users_root: Path | None = None) -> EmailRecords:
    """`users/<user>/memory/email/` for the configured user."""
    root = Path(users_root) if users_root is not None else USERS_DATA_ROOT
    return EmailRecords(root / user_id / "memory" / "email")
