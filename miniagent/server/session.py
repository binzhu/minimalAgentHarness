"""The long-lived session: one conversation that outlives every terminal.

The server process owns an `Agent`. Two structures live here and are kept
apart (see `statusUpdate/2026-12-11T20-05-transcript-context-split-design.md`):

* the **record** — `agent.messages`, every message ever, append-only. It is
  what the UI renders and what `/transcript` returns. Only a failed turn and
  an explicit `/reset` take anything out of it.
* the **window** — `system + latest summary + messages[context_start:]`, the
  only thing the model ever sees. Compaction moves `context_start` and sets
  the summary; it never touches a message.

`Conversation` decides where the record's active window is kept — by default
nowhere, with the server passing a JSON-file store so the conversation also
outlives the process. Clients are windows onto it, not owners of it.

Five things live here, and four of them are delegated:

* **ownership** — a lease naming the one client allowed to drive (`lease.py`),
* **events** — a sequence number, a replay ring, and fan-out (`events.py`),
* **the record** — an agent plus where the active window is kept
  (`conversation.py`), which is the seam persistence and multi-chat grow from,
* **the context budget** — after a turn, seal the older part and summarise it
  once the context it left behind is over the trigger (`compaction.py`),
* **turns** — run one at a time, and roll back a turn that produced no answer.

Deliberately absent: aborting a turn. A turn is seconds long and always ends
with a valid transcript, which is the property that keeps the next request
acceptable to the model server. A takeover during a turn is therefore *refused*
rather than granted, and shutdown waits for the turn instead of killing it.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from typing import Any, Callable

from ..agent.archive import Archive
from ..agent.compaction import Compactor
from .conversation import Conversation, active_window
from .events import EventBus
from ..agent.harness import Agent
from ..knowledge.service import KnowledgeService
from .lease import LEASE_TTL, Lease
from ..log import log

# How long a turn sent during the post-turn compaction window waits
# for housekeeping to finish instead of being refused. The window is
# one summarisation call; this is a ceiling, not a target.
COMPACT_WAIT_SECONDS = 60.0


# How many newest sealed segments a transcript reload serves on top of
# the live window. Everything older stays in the archive and the page
# reaches it through the scroll-back paging (`/history?before=<seq>`).
RELOAD_SEGMENTS = 1


# Shown in the log after a compaction, but never appended to the transcript and
# never sent to the model: the summary is what it remembers, this is just for
# the person watching.
COMPACT_NOTICE = ("Conversation compacted. I still remember the key things "
                  "we talked about.")


# Appended as an assistant message when a turn runs out of steps, so the chat
# says why the answer stopped and the partial work is not left unexplained.
# It is a stored message (unlike COMPACT_NOTICE): a reload has to show it too,
# and the next turn continues from the work that was already done.
STEP_LIMIT_NOTICE = ("I had to stop after {steps} steps, the limit for one "
                     "reply, before I finished. Everything above is what I did "
                     "up to that point, and it may be incomplete. Send another "
                     "message and I will carry on from here.")


# Appended as an assistant message when the harness ends a turn because the
# model kept re-issuing the same tool call, mirroring STEP_LIMIT_NOTICE: the
# partial work is kept and the chat says why the answer stopped.
DOOM_LOOP_NOTICE = ("I had to stop: I kept repeating the same tool call with "
                    "the same result and the harness ended the turn to break "
                    "the loop. Everything above is what I did up to that "
                    "point, and it may be incomplete. Send another message and "
                    "I will carry on from here.")


# Appended as an assistant message when a turn fails outright (a provider or
# harness error), so the transcript records why it stopped. Like the step-limit
# notice it is a stored message — but it is also flagged `failed`, so the note
# and the failed turn's messages it follows are kept on the record while every
# context-building path skips them: the failure never reaches the model.
FAILED_TURN_NOTICE = ("The last attempt did not finish — {error}. Nothing "
                      "above it is carried into the next reply; send your "
                      "message again if you want to try once more.")


class Session:
    """The conversation, its lease, and the clients watching it."""

    def __init__(self, agent: Agent, lease_ttl: float = LEASE_TTL,
                 conversation: Conversation | None = None,
                 events: EventBus | None = None,
                 compactor: Compactor | None = None,
                 archive: Archive | None = None,
                 reasoning_effort: str | None = None,
                 on_turn: Callable[[], None] | None = None,
                 on_first_turn: Callable[[str, str], None] | None = None,
                 knowledge: KnowledgeService | None = None,
                 activity: Any | None = None) -> None:
        self.agent = agent
        self.activity = activity
        self.conversation = conversation or Conversation(agent)
        # The harness logs doom-loop trips with the chat id; it does not know
        # the conversation, so the session tells it.
        self.agent.log_tag = str(getattr(self.conversation, "id", "?") or "?")
        self.events = events or EventBus()
        self.lease = Lease(lease_ttl)
        self.lease_ttl = lease_ttl
        self.started_at = time.time()
        # None means "never summarise": the transcript grows until the model
        # refuses it, which is the right default for a caller that did not ask
        # for a context budget.
        self.compactor = compactor
        # The sealed half of the record: compaction writes segments and
        # summaries through it, and `transcript()` reads the newest segments
        # back to reconstruct the page. It is *not* written on reset — reset
        # clears the working conversation only, and these segments survive. It
        # defaults to the compactor's, so a caller that wires one does not have
        # to wire both.
        self.archive = (archive if archive is not None
                        else getattr(compactor, "archive", None))
        # Optional user-global knowledge memory. When present it distils
        # finished turns/segments on a background thread and never blocks a
        # turn or compaction; the server wraps the live context for injection.
        self.knowledge = knowledge
        self._distilling = False
        self._knowledge_timer: threading.Timer | None = None
        self._knowledge_generation = 0
        self._turns = 0

        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)

        self._busy = False
        # A turn has ended but its post-turn compaction is still running. It
        # keeps a new turn from starting under a transcript being rewritten,
        # without making the finished turn look busy to the page.
        self._compacting = False
        self._turn_seq = 0
        # How much Qwen4 thinks in this conversation: `off`, `low`, `high` or
        # `xhigh`. Per conversation, because it changes how this chat answers.
        # The caller resolves it: the user's own `reasoning_effort` in
        # users.json if set, else the server's `server.reasoning_effort` in
        # config/server.json, else the code default `low` (since 2026-12-14,
        # where it used to be unset — the template then reads the field as
        # `high`). Setting it explicitly keeps the slider and the wire form
        # in agreement from the first turn.
        self.reasoning_effort: str | None = reasoning_effort or "low"
        # Called when a turn is accepted, not when it ends. The server uses it
        # to move the chat to the top of the user's list; a session on its own
        # (a test, a script) simply has nothing to report to.
        self._on_turn = on_turn
        # Called with (question, answer) after the chat's first finished
        # answer, on its own thread. The server names the chat from it; the
        # session knows nothing about names, chat ids or storage.
        self._on_first_turn = on_first_turn
        # Where the running turn's messages start. A client that opens the page
        # mid-turn gets the transcript *without* that turn and replays it whole
        # from `_turn_seq`, so the user message is not shown twice.
        self._turn_msg_start = 0
        self._shutting_down = False
        # Set by `stop_turn`, polled by the turn thread. Cleared when a turn
        # starts, so a stop that lands just after one ends cannot end the next.
        self._cancel = threading.Event()
        # The last turn's suggestion actions, kept for the page and only for
        # the page: the tag is stripped from the stored answer, so without
        # this a reload between turns would drop the buttons before the next
        # turn starts. Never written to disk, never sent to the model; a new
        # turn replaces it, and `reset` clears it.
        self._last_suggest: list[dict] = []

        # The observability seam already existed on Agent; the session is simply
        # another consumer of it, and turns it into the event stream. The
        # toolbox gets the same channel, for tools that run a sub-agent and
        # want to report progress while the main loop waits.
        agent.on_event = self._on_agent_event
        agent.toolbox.on_event = self._on_agent_event

        # The active file holds the record's active window, not the context:
        # the system prompt and the summary are re-derived here, so the harness
        # sees a ready context (system + latest summary + active window) and a
        # resumed chat continues exactly where it left off. This handles both
        # the new format (active window only) and an old-format file (system +
        # summaries + tail) — `active_window` strips the context either way.
        self._rebuild_context()

    def _rebuild_context(self) -> None:
        """Restore the transcript and point the harness at the model's window.

        The transcript (`agent.messages`) holds the newest sealed segment plus
        the live window. The model reads `system + latest summary +
        messages[context_start:]`, and the harness composes that view itself, so
        startup only has to restore these messages and the two numbers. Older
        sealed messages stay in the archive for scroll-back. A version-1 file
        holds the active window only; its head is put back from the sealed
        segments here, so the record is whole from the first restart.
        """
        loaded = self.agent.messages
        if self.conversation.legacy:
            head = self.archive.messages() if self.archive is not None else []
            loaded = head + active_window(loaded)
            self.conversation.record = list(loaded)
            self.conversation.seal = len(head)
            self.conversation.legacy = False
        if not loaded:
            # A fresh chat: no system message yet. `ensure_system_message`
            # seeds it on the first turn, as it always has.
            self.agent.context_start = 0
            self.agent.summary = None
            return
        self.agent.summary = (self.archive.latest_summary()
                              if self.archive is not None else None)
        self.agent.messages = []
        self.agent.ensure_system_message()  # seeds [system], stamped with today
        self.agent.messages.extend(active_window(loaded))
        self.agent.context_start = min(1 + self.conversation.seal,
                                       len(self.agent.messages))

    # -- events ------------------------------------------------------------- #

    def _on_agent_event(self, event: str, payload: dict[str, Any]) -> None:
        # Remember the buttons above the composer, so a reload between turns
        # can draw them again. They are display state, not transcript: the
        # answer itself is stored without the tag.
        if event == "suggest":
            with self._lock:
                self._last_suggest = list(payload.get("actions") or [])
        self.emit(event, **payload)

    def emit(self, event: str, **payload: Any) -> None:
        self.events.emit(event, **payload)

    def subscribe(self, since: int = 0):
        return self.events.subscribe(since)

    def unsubscribe(self, sub) -> None:
        self.events.unsubscribe(sub)

    def close(self) -> None:
        """Tell every subscriber the process is going away, then hang up."""
        self._cancel_knowledge_timer()
        self._shutting_down = True
        self.emit("shutdown",
                  message="server stopped; reopen the page to continue")
        self.events.close_subscribers()

    # -- ownership ---------------------------------------------------------- #

    def _holder_info(self) -> dict | None:
        return self.lease.holder(self._busy)

    def _grant(self, client: str, host: str) -> dict:
        token = self.lease.issue(client, host)
        # Replaying from the start of the current turn lets a client that
        # reattaches mid-turn see what the agent is doing right now.
        since = self._turn_seq if self._busy else self.events.seq
        return {"ok": True, "lease": token, "since": since, "busy": self._busy}

    def attach(self, client: str, host: str) -> dict:
        with self._lock:
            if self._shutting_down:
                return {"ok": False, "reason": "shutting_down",
                        "message": "server is shutting down"}
            if self.lease.live():
                return {"ok": False, "reason": "held", "holder": self._holder_info()}
            return self._grant(client, host)

    def takeover(self, client: str, host: str) -> dict:
        """Ask for the session. Granted only while nothing is running.

        A turn is never interrupted: half a turn is not a conversation state
        anyone can resume from, and the model rejects the transcript.
        """
        with self._lock:
            if self._shutting_down:
                return {"ok": False, "reason": "shutting_down",
                        "message": "server is shutting down"}
            if self.lease.live():
                if self._busy or self._compacting:
                    return {
                        "ok": False,
                        "reason": "busy",
                        "message": "compacting the conversation, please wait"
                                   if self._compacting and not self._busy
                                   else "turn in progress, please wait",
                        "holder": self._holder_info(),
                    }
                self._detach_all("taken_over")
            return self._grant(client, host)

    def _detach_all(self, reason: str) -> None:
        self.emit("detached", reason=reason)
        self.events.close_subscribers()

    def verify(self, lease: str | None) -> bool:
        """Is this the live lease? Also counts as a sign of life."""
        with self._lock:
            return self.lease.verify(lease)

    def release(self, lease: str | None) -> None:
        with self._lock:
            self.lease.release(lease)

    # -- turns -------------------------------------------------------------- #

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def start_turn(self, text: str, images: list[str] | None = None,
                   files: list[dict] | None = None) -> dict:
        """Begin one turn. Attachments are store references, not bytes."""
        images = list(images or [])
        files = list(files or [])
        # An attachment on its own is a complete question ("what is
        # this?"), so emptiness is about having nothing at all to say.
        if not text.strip() and not images and not files:
            return {"ok": False, "reason": "empty", "message": "empty message"}
        with self._lock:
            if self._shutting_down:
                return {"ok": False, "reason": "shutting_down",
                        "message": "server is shutting down"}
            if self._compacting and not self._busy:
                # The post-turn compaction window: the transcript is being
                # summarised, not being answered. A message sent here used to
                # be refused with 409 and left sitting in the composer — now it
                # waits for housekeeping to finish, up to a ceiling. A full
                # turn still refuses: two answers at once would interleave.
                if not self._idle.wait_for(
                        lambda: not self._compacting and not self._busy,
                        COMPACT_WAIT_SECONDS):
                    return {"ok": False, "reason": "busy",
                            "message": "still compacting, please wait"}
            elif self._busy:
                return {"ok": False, "reason": "busy",
                        "message": "turn in progress, please wait"}
            self._cancel.clear()
            # The previous turn's suggestion cards belong to a finished answer;
            # this turn replaces them (or leaves none).
            self._last_suggest = []
            self._busy = True
            if self.activity is not None:
                try:
                    self.activity.start_turn()
                except Exception:  # noqa: BLE001 - bookkeeping must not fail a turn
                    pass
            self._cancel_knowledge_timer()
            self._turns += 1
            self._turn_seq = self.events.seq
            self._turn_msg_start = len(self.agent.messages)
        if self._on_turn is not None:
            try:
                self._on_turn()
            except Exception:  # noqa: BLE001 - bookkeeping must not fail a turn
                pass
        threading.Thread(target=self._turn, args=(text, images, files),
                         name="turn", daemon=True).start()
        return {"ok": True, "seq": self._turn_seq}

    def stop_turn(self) -> dict:
        """Ask the running turn to end early.

        Idempotent on purpose: the click and the turn's own ending race, so a
        stop that arrives after the answer is a no-op, not an error. The turn
        thread honours it between steps and inside a streaming read; a buffered
        (non-streaming) provider finishes its one request first.
        """
        with self._lock:
            if not self._busy:
                return {"ok": True, "stopping": False}
            self._cancel.set()
            return {"ok": True, "stopping": True}

    def _turn(self, text: str, images: list[str], files: list[dict]) -> None:
        try:
            self._run_turn(text, images, files)
        finally:
            if self.activity is not None:
                try:
                    self.activity.end_turn()
                except Exception:  # noqa: BLE001 - bookkeeping must not hide a turn
                    pass

    def _run_turn(self, text: str, images: list[str], files: list[dict]) -> None:
        turn_start = self._turn_msg_start
        ok = True
        stop_reason = "final_answer"
        steps = 0
        error: str | None = None
        try:
            result = self.agent.run(text, images=images, files=files,
                                    reasoning_effort=self.reasoning_effort,
                                    cancel=self._cancel.is_set)
            steps = result.steps
            stop_reason = result.stop_reason
            ok = result.stop_reason == "final_answer"
            error = result.error
        except Exception as exc:  # noqa: BLE001 - a harness bug must not kill the server
            stop_reason = "exception"
            error = f"{type(exc).__name__}: {exc}"
            ok = False
            self.emit("error", message=error)

        # A cancelled turn is kept: whatever the model had written stays in the
        # transcript, so the next message continues from it instead of asking
        # the question again. A turn that ran out of steps is kept too: it is a
        # normal ending, and its tool results belong to the question that was
        # asked. `ok` means "the page can keep drawing what it has" — a failed
        # turn no longer forces a re-read, because the record now keeps it too.
        kept = ok or stop_reason in {"cancelled", "max_steps", "doom_loop"}
        if not kept:
            # A turn that errored is NO LONGER deleted: the transcript keeps
            # everything, so the failure stays on the record. Its messages are
            # flagged `failed` instead, which every context-building path
            # (`Agent.context_messages` -> wire messages, context report,
            # compaction) skips, so the model never sees a failed turn — the
            # old rollback's guarantee, kept without losing the record.
            # Appending the note keeps the transcript valid for a reload and
            # explains, in plain words, why the turn ended without an answer.
            for message in self.agent.messages[max(turn_start, 0):]:
                message["failed"] = True
            note = FAILED_TURN_NOTICE.format(error=error or "unknown error")
            self.agent.messages.append(
                {"role": "assistant", "content": note, "time": time.time(),
                 "failed": True}
            )
            log(f"turn: {self._where()} failed ({stop_reason}: {error}); "
                f"{len(self.agent.messages) - max(turn_start, 0)} messages "
                f"kept in the transcript, flagged failed and skipped by the "
                f"context")

        # A step-limited turn keeps its partial work, and says so in the chat.
        # The message is an ordinary assistant message: it persists, so the
        # transcript a reload draws explains the stop, and the next turn starts
        # from a transcript that the model server accepts (tool results are
        # followed by an assistant message, never left as the last message).
        if stop_reason == "max_steps":
            notice = STEP_LIMIT_NOTICE.format(steps=steps)
            self.agent.messages.append(
                {"role": "assistant", "content": notice, "time": time.time()}
            )
            self.emit("assistant", step=0, content=notice, reasoning=None,
                      tool_calls=[], time=self.agent.messages[-1]["time"])
            log(f"turn: {self._where()} hit the step limit after {steps} "
                f"steps; partial work and a notice were kept")

        # A doom-looped turn keeps its partial work too, and says so in the
        # chat — the same shape as the step-limit case above.
        if stop_reason == "doom_loop":
            notice = DOOM_LOOP_NOTICE
            self.agent.messages.append(
                {"role": "assistant", "content": notice, "time": time.time()}
            )
            self.emit("assistant", step=0, content=notice, reasoning=None,
                      tool_calls=[], time=self.agent.messages[-1]["time"])
            log(f"turn: {self._where()} ended in a doom loop after {steps} "
                f"steps; partial work and a notice were kept")

        self._persist()

        # The answer is on disk before anything else happens. Compaction now
        # runs after the turn, on the transcript the response just produced:
        # measure the whole context first, then summarise if it is over the
        # trigger, so the user always gets their answer before housekeeping.
        with self._lock:
            self._compacting = True
            self._busy = False
            self._idle.notify_all()
        self.emit(
            "turn_end",
            ok=kept,
            stop_reason=stop_reason,
            steps=steps,
            messages=len(self.agent.messages),
            error=error,
        )
        try:
            if self._maybe_compact():
                # The live file held the pre-compaction transcript until now.
                self._persist()
        finally:
            with self._lock:
                self._compacting = False
                self._idle.notify_all()

        # Proactive memory: a quiet timer, not a call during the turn. Every
        # new turn resets it, so extraction only sees a chat that has stopped.
        self._schedule_knowledge()

        # The chat has an answer to be named after, so ask (off this thread: a
        # naming call must not delay the next turn). Only the first turn does
        # this — a later turn says nothing new about what the chat is for.
        self._name_first_turn(text, kept=kept and stop_reason == "final_answer")

    def _schedule_knowledge(self) -> None:
        """Reset the idle timer; extraction runs only after the chat goes quiet."""
        knowledge = self.knowledge
        if knowledge is None or knowledge.idle_seconds <= 0:
            return
        with self._lock:
            if self._shutting_down:
                return
            self._knowledge_generation += 1
            generation = self._knowledge_generation
            old = self._knowledge_timer
            self._knowledge_timer = None
        if old is not None:
            old.cancel()
        self._arm_knowledge_timer(knowledge.idle_seconds, generation)

    def _arm_knowledge_timer(self, delay: float, generation: int) -> None:
        timer = threading.Timer(
            max(0.01, delay), self._run_knowledge_idle, args=(generation,))
        timer.daemon = True
        with self._lock:
            if generation != self._knowledge_generation or self._shutting_down:
                return
            self._knowledge_timer = timer
        timer.start()

    def _cancel_knowledge_timer(self) -> None:
        with self._lock:
            self._knowledge_generation += 1
            timer = self._knowledge_timer
            self._knowledge_timer = None
        if timer is not None:
            timer.cancel()

    def _run_knowledge_idle(self, generation: int) -> None:
        activity = self.activity
        with self._lock:
            if generation != self._knowledge_generation or self._shutting_down:
                return
            self._knowledge_timer = None
            if self._busy or self._compacting or self._distilling:
                return
            if activity is not None and not activity.is_quiet():
                delay = max(1.0, activity.quiet_remaining())
            else:
                self._distilling = True
                delay = 0.0
        if delay:
            self._arm_knowledge_timer(delay, generation)
            return
        knowledge = self.knowledge

        def run() -> None:
            deferred = False
            try:
                stats = knowledge.extract_chat(source="idle")
                deferred = str(stats.get("status") or "") == "deferred"
            except Exception as exc:  # noqa: BLE001 - memory is best-effort
                log(f"knowledge: {self._where()} idle extraction failed: "
                    f"{type(exc).__name__}: {exc}")
            finally:
                with self._lock:
                    self._distilling = False
            if deferred:
                self._schedule_knowledge()

        threading.Thread(target=run, name="knowledge", daemon=True).start()

    def can_extract_knowledge(self) -> bool:
        """Could a catch-up worker safely extract this chat now?"""
        with self._lock:
            return not (self._shutting_down or self._busy
                        or self._compacting or self._distilling)

    def _name_first_turn(self, question: str, kept: bool) -> None:
        """Give the server the first exchange, once, if a namer is wired.

        `kept` says the turn ended on a real answer; a failed or stopped first
        turn has nothing worth naming the chat after, and the placeholder name
        simply stays.
        """
        if self._on_first_turn is None or not kept:
            return
        with self._lock:
            record = active_window(self.agent.messages)
            answers = [message for message in record
                       if message.get("role") == "assistant"
                       and not message.get("failed")
                       and isinstance(message.get("content"), str)
                       and message.get("content", "").strip()]
            asked = [message for message in record
                     if message.get("role") == "user"]
            # More than one question means this is not the first turn any more
            # — a reload, or two tabs, can start a second turn before the
            # first one names the chat.
            if len(asked) != 1 or not answers:
                return
            answer = answers[-1]["content"]
        threading.Thread(
            target=self._run_namer, args=(question, answer),
            name="chat-title", daemon=True,
        ).start()

    def _run_namer(self, question: str, answer: str) -> None:
        try:
            self._on_first_turn(question, answer)  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001 - naming is best effort
            log(f"title: {self._where()} could not name the chat: "
                f"{type(exc).__name__}: {exc}")

    def say(self, text: str, stop_reason: str = "scheduled") -> dict:
        """Append a message as the agent, without running a turn.

        The scheduler produces its reply in a separate agent — a task operator
        with its own prompt and no chat history — and this is how that reply
        lands in the conversation it was meant for. The events are the same
        pair a turn ends with, so an open page draws it exactly like any other
        answer.

        Refused while a turn is running: mid-turn the transcript ends on a tool
        result or on a question that is still being answered, and an assistant
        message wedged between those is a conversation the next request would
        be rejected for.
        """
        text = (text or "").strip()
        if not text:
            return {"ok": False, "reason": "empty", "message": "empty message"}
        with self._lock:
            refused = self._busy_refusal()
            if refused is not None:
                return refused
            self.agent.ensure_system_message()
            sent_at = time.time()
            # `scheduled` marks a message that came from the scheduler, not
            # from a chat turn: the page uses it to draw the message in its
            # own box instead of merging it with the assistant message above
            # it (there is no user message between the two).
            self.agent.messages.append({"role": "assistant", "content": text,
                                        "time": sent_at, "scheduled": True})
        self._persist()
        self.emit("assistant", step=0, content=text, reasoning=None, tool_calls=[],
                  time=sent_at)
        self.emit("turn_end", ok=True, stop_reason=stop_reason, steps=0,
                  messages=len(self.agent.messages), error=None)
        return {"ok": True}

    def _busy_refusal(self) -> dict | None:
        """Why a `say` cannot run now, or `None` when it can. Call with the lock."""
        if self._busy or self._compacting:
            return {"ok": False, "reason": "busy",
                    "message": "compacting the conversation, please wait"
                               if self._compacting and not self._busy
                               else "turn in progress, please wait"}
        if self._shutting_down:
            return {"ok": False, "reason": "shutting_down",
                    "message": "server is shutting down"}
        return None

    def say_many(self, texts: list[str], delay: float = 0.0,
                 stop_reason: str = "scheduled") -> dict:
        """Append several agent messages in order, with a typing pause.

        Before each message the page is told a reply is coming with a `typing`
        event, so it shows the typing dots for `delay` seconds. Then the
        message lands with the same events `say` uses. Onboarding uses this to
        send a new user's welcome as several short messages.
        """
        cleaned = [str(text or "").strip() for text in texts or []]
        cleaned = [text for text in cleaned if text]
        if not cleaned:
            return {"ok": False, "reason": "empty", "message": "empty message"}
        sent = 0
        for text in cleaned:
            with self._lock:
                refused = self._busy_refusal()
            if refused is not None:
                return (refused if sent == 0
                        else {"ok": True, "sent": sent})
            self.emit("typing", time=time.time())
            if delay > 0:
                time.sleep(delay)
            result = self.say(text, stop_reason=stop_reason)
            if not result.get("ok"):
                return (result if sent == 0
                        else {"ok": True, "sent": sent})
            sent += 1
        return {"ok": True, "sent": sent}

    def set_reasoning_effort(self, effort: str | None) -> dict:
        """How much reasoning Qwen4 does before answering, for this chat.

        Qwen4's chat template accepts exactly `off`, `low`, `high` and `xhigh`
        (`high` when the request says nothing). The old `none`/`default` pair
        was neither: `none` makes the template raise, which is why the switch
        looked broken. `default` now means the conversation default, `low`.
        Applies to the next turn, so it is allowed while one is running.
        """
        value = (effort or "").strip().lower()
        if value in {"", "default", "on", "auto"}:
            value = "low"   # the conversation default since 2026-12-14
        elif value == "none":
            value = "off"   # tolerate an old page that has not reloaded
        elif value not in {"off", "low", "high", "xhigh"}:
            return {"ok": False, "reason": "bad_effort",
                    "message": 'effort must be "off", "low", "high" or "xhigh"'}
        with self._lock:
            self.reasoning_effort = value
        return {"ok": True, "reasoning_effort": value}

    def _persist(self) -> None:
        """Hand the transcript to its store, if it has one.

        A failing store is reported, never fatal: a full disk must not leave
        the session permanently busy.
        """
        try:
            keep, base_seq = self._trim_point()
            self.conversation.save(keep=keep, base_seq=base_seq)
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            self.emit("error", message=f"could not persist the transcript: {exc}")

    def _trim_point(self) -> tuple[int | None, int | None]:
        """How much sealed history the transcript file keeps, and from where.

        The file holds the newest sealed segment plus the live window. Older
        segments are read from the archive on scroll-back, and a reload starts
        again from this file, so that older part is deliberately not saved.
        `None` means nothing is sealed, or there is no archive: save the whole
        record.
        """
        if self.archive is None or self.agent.context_start <= 1:
            return None, None
        newest = self.archive.history(limit=1)
        if not newest:
            return None, None
        page = newest[0]
        messages = page.get("messages") or []
        seq = page.get("seq")
        if not messages or not isinstance(seq, int):
            return None, None
        return len(messages), seq

    def _maybe_compact(self) -> bool:
        """Summarise the older part of the transcript after a finished turn.

        Runs after the answer is complete and persisted, so the trigger sees
        the context the response actually left behind. `_compacting` keeps a
        new turn from starting while the transcript is rewritten. The `compact`
        event carries a display note that each window draws as a log line; the
        transcript itself is untouched, so nothing re-reads it.
        """
        where = self._where()
        if self.compactor is None:
            return False
        compactor = self.compactor
        started = time.monotonic()
        tokens = self.agent.context_report().tokens
        if not compactor.needed(tokens):
            return False
        try:
            result = compactor.compact(self.agent.messages, tokens,
                                       start=self.agent.context_start)
        except Exception as exc:  # noqa: BLE001 - a summary is an optimisation
            log(f"compaction: {where} failed after "
                f"{time.monotonic() - started:.1f}s: "
                f"{type(exc).__name__}: {exc}")
            self.emit("error", message=f"could not compact the transcript: {exc}")
            return False
        if result is None:
            # Visible in the log: the context is over the trigger but there is
            # no turn boundary to cut at, so nothing could be summarised. This
            # used to be silent, which is how a conversation grew past its
            # window with no summary and no notice.
            log(f"compaction: {where} skipped — only the kept tail is in the "
                f"window (~{tokens:,} tokens); nothing before it to summarise")
            return False
        # Only the model's view moves. The dropped stretch is already in the
        # archive, so a compaction can never make a message disappear.
        self.agent.summary = result.summary
        self.agent.context_start = result.cut
        # Anti-thrash check: re-measure with the same metric the trigger used
        # (content + tool calls + schemas) and say so plainly when compaction
        # could not bring the context back under it. That means the configured
        # window is too small for this conversation's floor — system + summary
        # + kept tail + a turn — and compaction alone cannot fix it; every
        # further turn will compact again. The conversation still runs (the
        # trim is the only lever), so this warns rather than refuses.
        notice = COMPACT_NOTICE
        after = self.agent.context_report().tokens
        if after >= self.compactor.trigger_tokens:
            notice += (f" Note: the context is still over the compact trigger "
                       f"(~{after:,} of {self.compactor.trigger_tokens:,} "
                       f"tokens) — the configured window is too small for this "
                       f"conversation; raise maxContext to stop compacting "
                       f"every turn.")
        # One measurement, one number: the event reports the same count the
        # trigger and the warning above used, rather than a second estimate of
        # the same transcript measured with a different rule.
        result = replace(result, tokens_after=after)
        log(f"compacted: {result.line} (segment {result.segment})")
        # The notice rides with the event so each window can draw it as a log
        # line at the current point. It never enters `agent.messages`, so it is
        # neither persisted nor sent to the model, and the transcript on screen
        # is not redrawn — compaction trims the context only.
        self.emit("compact", notice=notice, **result.as_event())
        return True

    def _where(self) -> str:
        """The chat this log line is about, so two users' lines are told apart."""
        return str(getattr(self.conversation, "id", "?") or "?")

    def reset(self) -> dict:
        """Clear the context and the active transcript. No archiving, no summary.

        The user chose to start over, and the data in the current chat is lost,
        deliberately. The sealed segments, summaries and index survive — they
        are the record, and the record's "nothing is ever deleted" invariant
        outranks reset. So a reload after reset partially resurrects the
        conversation (everything within the 5 most recent segments); older
        history is reachable only by scrolling back. A chat that never
        compacted has no segments, so for it nothing resurrects — the one case
        where reset is total loss, accepted because the user asked for it.
        """
        with self._lock:
            if self._busy or self._compacting:
                return {"ok": False, "reason": "busy",
                        "message": "compacting the conversation, please wait"
                                   if self._compacting and not self._busy
                                   else "turn in progress, please wait"}
            self.conversation.reset()
            # The cleared conversation's cards must not survive it.
            self._last_suggest = []
        self.emit("reset", messages=0)
        return {"ok": True}

    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._idle:
            if not self._busy and not self._compacting:
                return True
            return self._idle.wait_for(
                lambda: not self._busy and not self._compacting, timeout)

    # -- reporting ---------------------------------------------------------- #

    def transcript(self) -> dict:
        """Reconstruct the page for a reload: live window plus newest segments.

        The served messages are the newest sealed segment plus the live window
        — what the transcript file holds. Scroll-back pages older segments from
        the archive; they live in the page only and are dropped on reload, so a
        reload starts again from the last segment plus the window.
        `oldest_segment` is the cursor the page passes back to `/history`; when
        nothing is older, it is None and `complete` is True. A file from an
        older format holds the whole record instead, so its cut is worked out
        from the segments. Summaries never appear (they are context, not
        record). While a turn is running the result stops short of it, because
        the turn is replayed from `since` instead — once as events, not twice.
        """
        with self._lock:
            if self._busy:
                source = self.agent.messages[: self._turn_msg_start]
                since = self._turn_seq
            else:
                source = self.agent.messages
                since = self.events.seq
            # Version 3 files hold exactly the newest sealed segment plus the
            # live window, so the page gets the file as it is; scroll-back
            # asks for the segments before `base_seq`. An older file holds the
            # whole record, so cut the sealed head at the newest segments to
            # serve the same shape, without drawing a message twice.
            base = getattr(self.conversation, "base_seq", None)
            cut = 0
            oldest_segment = None
            if base is not None:
                oldest_segment = base - 1 if base > 1 else None
                complete = oldest_segment is None
            else:
                complete = True
                seal = max(0, int(getattr(self.conversation, "seal", 0) or 0))
                if self.archive is not None and seal > 0:
                    newest = self.archive.history(before=None,
                                                  limit=RELOAD_SEGMENTS)
                    held = min(seal, sum(len(page.get("messages") or [])
                                         for page in newest))
                    if held < seal:
                        cut = seal - held
                        older_seq = self.archive.last_seq() - len(newest)
                        if older_seq >= 1:
                            oldest_segment = older_seq
                            complete = not self.archive.has_before(older_seq)
                        else:
                            complete = False
            messages = [
                {"role": message.get("role"),
                 "content": message.get("content") or "",
                 "time": message.get("time"),
                 # Display-only: the page replays the thinking channel after a
                 # reload. It never goes back to the model (`_wire_messages`
                 # strips it) and never counts toward the context budget.
                 "reasoning": message.get("reasoning"),
                 # A step that only thought and called a tool has no content;
                 # the page needs to know there was a call to render the step.
                 "tool_calls": message.get("tool_calls"),
                 # Display-only: the page draws tool results as "NAME · result"
                 # after a reload, same as the live event. `_wire_messages`
                 # strips it before the provider sees the message.
                 "name": message.get("name"),
                 # Display-only: the page draws a scheduled message in its own
                 # box instead of merging it with the answer above it.
                 "scheduled": message.get("scheduled")}
                for message in active_window(source)[cut:]
            ]
            return {"messages": messages, "since": since, "busy": self._busy,
                    "seq": self.events.seq, "oldest_segment": oldest_segment,
                    "complete": complete,
                    # The last finished turn's suggestion cards. Display-only:
                    # they are not in the messages above, and an empty list
                    # means the answer offered none.
                    "suggestions": list(self._last_suggest)}

    def attachment_ids(self) -> list[str]:
        """Every attachment id the record still refers to.

        The active window (from the restored context) plus the sealed segments.
        Upload retention runs this at startup; scanning only the context would
        miss an attachment that solely an archived message points at, and its
        bytes would be garbage-collected — breaking that message's render after
        a reload. The segments are the record's other half, so they count too.
        """
        ids = list(self.conversation.attachment_ids())
        if self.archive is not None:
            ids.extend(self.archive.attachment_ids())
        return ids

    def begin_shutdown(self) -> None:
        self._cancel_knowledge_timer()
        with self._lock:
            self._shutting_down = True

    def status(self) -> dict:
        with self._lock:
            report = self.agent.context_report()
            context: dict[str, Any] = {
                "chars": report.chars,
                "tokens": report.tokens,
                # What produced the token numbers: the model's own tokenizer
                # when one is installed and mapped, else chars / 4.
                "token_source": report.source,
                "sections": [
                    {"label": section.label, "count": section.count,
                     "chars": section.chars, "tokens": section.tokens}
                    for section in report.sections
                ],
            }
            if self.compactor is not None and self.compactor.limit_tokens > 0:
                # The page shows these two numbers beside /context, so the
                # budget is visible rather than something that just happens.
                context["limit_tokens"] = self.compactor.limit_tokens
                context["compact_at"] = self.compactor.trigger_tokens
            # What the model would be sent, which is smaller than the record
            # once a compaction has moved the window.
            context["messages"] = len(self.agent.context_messages())
            return {
                "state": "shutting_down" if self._shutting_down else "running",
                "busy": self._busy,
                "uptime": round(time.time() - self.started_at, 1),
                "messages": len(self.agent.messages),
                "model": getattr(self.agent.provider, "model", None),
                "holder": self._holder_info(),
                "context": context,
            }
