"""Ownership of a conversation: one client drives, everyone else watches.

A lease is a token plus the time it was last seen. It answers exactly two
questions — "is anyone driving?" and "is this caller the driver?" — and it does
not know about turns, events, or HTTP. That separation is what a later change
to per-user or per-chat ownership needs: the policy ("who may hold it") lives
in `Session`, the state ("who does hold it") lives here.

Not thread-safe by design: the session holds its lock around every call, so
the lease needs no second lock and cannot deadlock against the event bus.
"""

from __future__ import annotations

import hmac
import secrets
import time

# Seconds without a ping before a lease is considered abandoned. Four client
# heartbeats: long enough to survive a slow request, short enough that a
# laptop that slept is not locked out for long.
LEASE_TTL = 60.0


class Lease:
    """The live ownership token, or none."""

    def __init__(self, ttl: float = LEASE_TTL) -> None:
        self.ttl = ttl
        self.token: str | None = None
        self._seen = 0.0
        self._holder: dict | None = None

    def live(self) -> bool:
        return (self.token is not None
                and (time.monotonic() - self._seen) < self.ttl)

    def issue(self, client: str, host: str) -> str:
        """Make a new token the only live one, and remember who holds it."""
        self.token = secrets.token_hex(16)
        self._seen = time.monotonic()
        self._holder = {"client": client, "host": host, "since": time.time()}
        return self.token

    def verify(self, candidate: str | None) -> bool:
        """Is this the live token? A successful check also counts as a heartbeat."""
        if not self.live() or not candidate or not self.token:
            return False
        if not hmac.compare_digest(candidate, self.token):
            return False
        self._seen = time.monotonic()
        return True

    def release(self, candidate: str | None) -> None:
        if self.token and candidate and hmac.compare_digest(candidate, self.token):
            self.token = None
            self._holder = None

    def holder(self, busy: bool) -> dict | None:
        """Who holds it, in the words the status endpoint and the CLI use."""
        if self._holder is None:
            return None
        info = dict(self._holder)
        info["state"] = "working" if busy else "idle"
        info["seen_ago"] = round(time.monotonic() - self._seen, 1)
        return info
