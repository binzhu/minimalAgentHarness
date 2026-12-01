"""The long-lived session: one conversation that outlives every terminal.

The server process owns an `Agent`. Its `messages` list *is* the session — there
is no persistence layer here, so "the conversation" and "the transcript in
memory" are the same object, and it dies with the process. Clients are windows
onto it, not owners of it.

Only four things live here, and three of them are delegated:

* **ownership** — a lease naming the one client allowed to drive (`lease.py`),
* **events** — a sequence number, a replay ring, and fan-out (`events.py`),
* **the transcript** — an agent plus where its messages are kept
  (`conversation.py`), which is the seam persistence and multi-chat grow from,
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

from .conversation import Conversation
from .events import EventBus
from .harness import Agent
from .lease import LEASE_TTL, Lease


class Session:
    """The conversation, its lease, and the clients watching it."""

    def __init__(self, agent: Agent, lease_ttl: float = LEASE_TTL,
                 conversation: Conversation | None = None,
                 events: EventBus | None = None) -> None:
        self.agent = agent
        self.conversation = conversation or Conversation(agent)
        self.events = events or EventBus()
        self.lease = Lease(lease_ttl)
        self.lease_ttl = lease_ttl
        self.started_at = time.time()

        self._lock = threading.RLock()
        self._idle = threading.Condition(self._lock)

        self._busy = False
        self._turn_seq = 0
        # Where the running turn's messages start. A client that opens the page
        # mid-turn gets the transcript *without* that turn and replays it whole
        # from `_turn_seq`, so the user message is not shown twice.
        self._turn_msg_start = 0
        self._shutting_down = False

        # The observability seam already existed on Agent; the session is simply
        # another consumer of it, and turns it into the event stream.
        agent.on_event = self._on_agent_event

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
        self.emit("shutdown", message="server stopped; session context discarded")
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
            self._busy = True
            self._turn_seq = self.events.seq
            self._turn_msg_start = len(self.agent.messages)
        threading.Thread(target=self._turn, args=(text, images, files),
                         name="turn", daemon=True).start()
        return {"ok": True, "seq": self._turn_seq}

    def _turn(self, text: str, images: list[str], files: list[dict]) -> None:
        turn_start = len(self.agent.messages)
        ok = True
        stop_reason = "final_answer"
        steps = 0
        error: str | None = None
        try:
            result = self.agent.run(text, images=images, files=files)
            steps = result.steps
            stop_reason = result.stop_reason
            ok = result.stop_reason == "final_answer"
            error = result.error
        except Exception as exc:  # noqa: BLE001 - a harness bug must not kill the server
            stop_reason = "exception"
            error = f"{type(exc).__name__}: {exc}"
            ok = False
            self.emit("error", message=error)

        if not ok:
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
            ok=ok,
            stop_reason=stop_reason,
            steps=steps,
            messages=len(self.agent.messages),
            error=error,
        )

    def _persist(self) -> None:
        """Hand the transcript to its store, if it has one.

        A failing store is reported, never fatal: a full disk must not leave
        the session permanently busy.
        """
        try:
            self.conversation.save()
        except Exception as exc:  # noqa: BLE001 - persistence is best-effort
            self.emit("error", message=f"could not persist the transcript: {exc}")

    def reset(self) -> dict:
        with self._lock:
            if self._busy:
                return {"ok": False, "reason": "busy",
                        "message": "turn in progress, please wait"}
            self.conversation.reset()
        self.emit("reset", messages=0)
        return {"ok": True}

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
                {"role": message.get("role"), "content": message.get("content") or ""}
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
            return {
                "state": "shutting_down" if self._shutting_down else "running",
                "busy": self._busy,
                "uptime": round(time.time() - self.started_at, 1),
                "messages": len(self.agent.messages),
                "model": getattr(self.agent.provider, "model", None),
                "holder": self._holder_info(),
                "context": {
                    "chars": report.chars,
                    "tokens": report.tokens,
                    "sections": [
                        {"label": section.label, "count": section.count,
                         "chars": section.chars, "tokens": section.tokens}
                        for section in report.sections
                    ],
                },
            }