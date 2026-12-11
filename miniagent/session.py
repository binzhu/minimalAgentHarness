"""The long-lived session: one conversation that outlives every terminal.

The server process owns an `Agent`. Its `messages` list *is* the session, and
`Conversation` decides where a copy of it is kept — by default nowhere, with
the server passing a JSON-file store so the conversation also outlives the
process. Clients are windows onto it, not owners of it.

Five things live here, and four of them are delegated:

* **ownership** — a lease naming the one client allowed to drive (`lease.py`),
* **events** — a sequence number, a replay ring, and fan-out (`events.py`),
* **the transcript** — an agent plus where its messages are kept
  (`conversation.py`), which is the seam persistence and multi-chat grow from,
* **the context budget** — summarise the older half before a turn that would
  otherwise be too big (`compaction.py`),
* **turns** — run one at a time, and roll back a turn that produced no answer.

Deliberately absent: aborting a turn. A turn is seconds long and always ends
with a valid transcript, which is the property that keeps the next request
acceptable to the model server. A takeover during a turn is therefore *refused*
rather than granted, and shutdown waits for the turn instead of killing it.
"""

from __future__ import annotations

import threading
import time
from typing import Any

from .archive import Archive
from .compaction import Compactor
from .conversation import Conversation
from .events import EventBus
from .harness import Agent
from .lease import LEASE_TTL, Lease


class Session:
    """The conversation, its lease, and the clients watching it."""

    def __init__(self, agent: Agent, lease_ttl: float = LEASE_TTL,
                 conversation: Conversation | None = None,
                 events: EventBus | None = None,
                 compactor: Compactor | None = None,
                 archive: Archive | None = None) -> None:
        self.agent = agent
        self.conversation = conversation or Conversation(agent)
        self.events = events or EventBus()
        self.lease = Lease(lease_ttl)
        self.lease_ttl = lease_ttl
        self.started_at = time.time()
        # None means "never summarise": the transcript grows until the model
        # refuses it, which is the right default for a caller that did not ask
        # for a context budget.
        self.compactor = compactor
        # Where a transcript that is about to be discarded is written first.
        # Compaction archives through its own reference; this one is what
        # `reset()` writes through, so a conversation that never compacted is
        # still on disk after the reset. It defaults to the compactor's, so a
        # caller that wires one does not have to wire both.
        self.archive = (archive if archive is not None
                        else getattr(compactor, "archive", None))

        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)

        self._busy = False
        self._turn_seq = 0
        # How the model is asked to answer in this conversation: `None` keeps
        # the model server's own default, `"none"` turns its reasoning pass
        # off. Per conversation, because it changes how this chat answers —
        # and it starts as the default, so a chat behaves as it always did
        # until someone clicks the switch.
        self.reasoning_effort: str | None = None
        # Where the running turn's messages start. A client that opens the page
        # mid-turn gets the transcript *without* that turn and replays it whole
        # from `_turn_seq`, so the user message is not shown twice.
        self._turn_msg_start = 0
        self._shutting_down = False
        # Set by `stop_turn`, polled by the turn thread. Cleared when a turn
        # starts, so a stop that lands just after one ends cannot end the next.
        self._cancel = threading.Event()

        # The observability seam already existed on Agent; the session is simply
        # another consumer of it, and turns it into the event stream. The
        # toolbox gets the same channel, for tools that run a sub-agent and
        # want to report progress while the main loop waits.
        agent.on_event = self._on_agent_event
        agent.toolbox.on_event = self._on_agent_event

    # -- events ------------------------------------------------------------- #

    def _on_agent_event(self, event: str, payload: dict[str, Any]) -> None:
        self.emit(event, **payload)

    def emit(self, event: str, **payload: Any) -> None:
        self.events.emit(event, **payload)

    def subscribe(self, since: int = 0):
        return self.events.subscribe(since)

    def unsubscribe(self, sub) -> None:
        self.events.unsubscribe(sub)

    def close(self) -> None:
        """Tell every subscriber the process is going away, then hang up."""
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
                if self._busy:
                    return {
                        "ok": False,
                        "reason": "busy",
                        "message": "turn in progress, please wait",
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
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "busy",
                        "message": "turn in progress, please wait"}
            # An attachment on its own is a complete question ("what is
            # this?"), so emptiness is about having nothing at all to say.
            if not text.strip() and not images and not files:
                return {"ok": False, "reason": "empty", "message": "empty message"}
            self._cancel.clear()
            self._busy = True
            self._turn_seq = self.events.seq
            self._turn_msg_start = len(self.agent.messages)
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
        # Before the first request, not after the turn: compacting at the start
        # is what keeps this request from being the one the model refuses, and
        # it also trims a transcript restored from disk before it is sent once.
        # It also runs while _busy is held, so no second turn can start under
        # a transcript that is being rewritten.
        self._maybe_compact()
        with self._lock:
            # Compaction rewrote the transcript, so both boundaries move with it.
            self._turn_msg_start = len(self.agent.messages)
            self._turn_seq = self.events.seq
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
        # the question again. `ok` therefore means "what the page drew is what
        # the transcript holds", not "the model finished" — which is exactly
        # what the page uses it for (a failed turn is re-read, this one is not).
        kept = ok or stop_reason == "cancelled"
        if not kept:
            # Rollback invariant: a turn that did not end in an answer is
            # removed whole. Popping only the trailing user message is not
            # enough — a failed multi-step turn can end on tool results, and
            # those belong to a question that is no longer being asked.
            del self.agent.messages[max(turn_start, 0):]

        self._persist()

        with self._lock:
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
            if self._busy:
                return {"ok": False, "reason": "busy",
                        "message": "turn in progress, please wait"}
            if self._shutting_down:
                return {"ok": False, "reason": "shutting_down",
                        "message": "server is shutting down"}
            self.agent.ensure_system_message()
            sent_at = time.time()
            self.agent.messages.append({"role": "assistant", "content": text,
                                        "time": sent_at})
        self._persist()
        self.emit("assistant", step=0, content=text, reasoning=None, tool_calls=[],
                  time=sent_at)
        self.emit("turn_end", ok=True, stop_reason=stop_reason, steps=0,
                  messages=len(self.agent.messages), error=None)
        return {"ok": True}

    def set_reasoning_effort(self, effort: str | None) -> dict:
        """Turn the reasoning pass off for this conversation, or back on.

        Two values on purpose. A provider accepts a range of efforts, but this
        switch is a yes/no about whether an answer should pay for thinking
        first, and a free-form string would be a setting nobody could predict.
        It applies to the next turn, so it is allowed while one is running.
        """
        value = (effort or "").strip().lower()
        if value in {"", "default", "on", "auto"}:
            value = None
        elif value in {"none", "off"}:
            value = "none"
        else:
            return {"ok": False, "reason": "bad_effort",
                    "message": 'effort must be "none" or "default"'}
        with self._lock:
            self.reasoning_effort = value
        return {"ok": True, "reasoning_effort": value}

    def _persist(self) -> None:
        """Hand the transcript to its store, if it has one.

        A failing store is reported, never fatal: a full disk must not leave
        the session permanently busy.
        """
        try:
            self.conversation.save()
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            self.emit("error", message=f"could not persist the transcript: {exc}")

    def _maybe_compact(self) -> None:
        """Summarise the older part of the transcript when it is nearly full.

        Runs at the start of a turn, while it holds the turn lock: nothing is
        mid-flight, so rewriting the transcript cannot race a request, and no
        client is left patching a transcript that changed under it — the
        `compact` event tells every window to re-read it.
        """
        if self.compactor is None:
            return
        tokens = self.agent.context_report().tokens
        if not self.compactor.needed(tokens):
            return
        try:
            result = self.compactor.compact(self.agent.messages, tokens)
        except Exception as exc:  # noqa: BLE001 - a summary is an optimisation
            self.emit("error", message=f"could not compact the transcript: {exc}")
            return
        if result is None:
            return
        self.emit("compact", **result.as_event())
        # A client that resyncs because of this event must resume *after* it,
        # or it would replay the event and resync again, forever.
        self._turn_seq = self.events.seq

    def reset(self) -> dict:
        """End this conversation, archiving it first.

        `Conversation.reset()` clears the messages and deletes the live file, so
        without this the one copy of a chat that never compacted would be gone.
        A reset that cannot archive is refused rather than allowed to destroy
        the only copy: the caller can retry, and the transcript is still there.
        """
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "busy",
                        "message": "turn in progress, please wait"}
            try:
                self._archive_final()
            except Exception as exc:  # noqa: BLE001 - losing the chat is worse
                self.emit("error",
                          message=f"could not archive the transcript: {exc}")
                return {"ok": False, "reason": "archive_failed",
                        "message": f"the transcript could not be archived: {exc}"}
            self.conversation.reset()
        self.emit("reset", messages=0)
        return {"ok": True}

    def _archive_final(self) -> None:
        """Write the live messages as one last segment. No summary: nothing
        will load this conversation again."""
        if self.archive is None:
            return
        messages = [message for message in self.agent.messages
                    if message.get("role") != "system"]
        if messages:
            self.archive.write_final(messages)

    def wait_idle(self, timeout: float | None = None) -> bool:
        with self._idle:
            if not self._busy:
                return True
            return self._idle.wait_for(lambda: not self._busy, timeout)

    # -- reporting ---------------------------------------------------------- #

    def transcript(self) -> dict:
        """The conversation, plus the sequence number a client resumes from.

        The replay ring only keeps the recent past, so a long conversation
        cannot be rebuilt from events alone; this hands over the messages
        themselves. While a turn is running they stop short of it, because the
        turn is replayed from `since` instead — once as events, not twice.
        """
        with self._lock:
            if self._busy:
                source = self.agent.messages[: self._turn_msg_start]
                since = self._turn_seq
            else:
                source = self.agent.messages
                since = self.events.seq
            messages = [
                {"role": message.get("role"),
                 "content": message.get("content") or "",
                 "time": message.get("time")}
                for message in source
                if message.get("role") != "system"
            ]
            return {"messages": messages, "since": since, "busy": self._busy,
                    "seq": self.events.seq}

    def begin_shutdown(self) -> None:
        with self._lock:
            self._shutting_down = True

    def status(self) -> dict:
        with self._lock:
            report = self.agent.context_report()
            context: dict[str, Any] = {
                "chars": report.chars,
                "tokens": report.tokens,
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
            return {
                "state": "shutting_down" if self._shutting_down else "running",
                "busy": self._busy,
                "uptime": round(time.time() - self.started_at, 1),
                "messages": len(self.agent.messages),
                "model": getattr(self.agent.provider, "model", None),
                "holder": self._holder_info(),
                "context": context,
            }
