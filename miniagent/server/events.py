"""Event fan-out: sequence numbers, a replay ring, and subscribers.

The session emits; every open window listens. Keeping that here rather than in
`session.py` is what will let several conversations (or several users) own
independent streams without copying the ring and the backlog logic: a future
`ChatRegistry` constructs one `EventBus` per conversation, or shares one and
tags records with a chat id — either way, this file does not change.

Nothing in here knows what an event means. `emit()` takes a name and a payload,
numbers it, keeps the recent past, and hands it to whoever is subscribed.
"""

from __future__ import annotations

import threading
from collections import deque
from typing import Any

# Events kept for replay. A reattaching client asks for everything after the
# sequence number it last saw; if that point has aged out it gets a `gap`.
RING_SIZE = 10000

# Per-client backlog before we start dropping the oldest events. A client that
# stops reading must never stall the agent.
CLIENT_BACKLOG = 500


class Subscriber:
    """One connected client's queue of events.

    Bounded on purpose. On overflow the oldest event is dropped and the client
    is told where the replay resumes, so a slow terminal degrades to "you
    missed a burst" instead of to memory growth or a stuck turn.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._items: deque[dict] = deque()
        self._gap_from: int | None = None
        self.closed = False

    def push(self, record: dict, gap_from: int) -> None:
        with self._cond:
            if self.closed:
                return
            if len(self._items) >= CLIENT_BACKLOG:
                self._items.popleft()
                self._gap_from = gap_from
            self._items.append(record)
            self._cond.notify()

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    def next_batch(self, timeout: float) -> tuple[list[dict], int | None]:
        """Block up to `timeout`; return the queued records and a gap marker."""
        with self._cond:
            if not self._items and self._gap_from is None and not self.closed:
                self._cond.wait(timeout)
            items = list(self._items)
            self._items.clear()
            gap, self._gap_from = self._gap_from, None
            return items, gap


class EventBus:
    """A numbered event history and the set of clients reading it."""

    def __init__(self, ring_size: int = RING_SIZE) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._ring: deque[dict] = deque(maxlen=ring_size)
        self._subs: set[Subscriber] = set()

    @property
    def seq(self) -> int:
        with self._lock:
            return self._seq

    def emit(self, event: str, **payload: Any) -> None:
        with self._lock:
            self._seq += 1
            record = {"seq": self._seq, "event": event, **payload}
            self._ring.append(record)
            oldest = self._ring[0]["seq"]
            subs = list(self._subs)
        for sub in subs:
            sub.push(record, oldest)

    def subscribe(self, since: int = 0) -> Subscriber:
        """A new event consumer, starting just after `since`."""
        sub = Subscriber()
        with self._lock:
            oldest = self._ring[0]["seq"] if self._ring else 0
            replay = [record for record in self._ring if record["seq"] > since]
            self._subs.add(sub)
        for record in replay:
            sub.push(record, oldest)
        return sub

    def unsubscribe(self, sub: Subscriber) -> None:
        with self._lock:
            self._subs.discard(sub)

    def close_subscribers(self) -> None:
        """Hang up on everyone, without emitting anything first."""
        with self._lock:
            subs = list(self._subs)
            self._subs.clear()
        for sub in subs:
            sub.close()
