"""One poller per connected user.

Each user whose mailbox is connected gets their own `EmailService` thread,
state file, records folder, reminder owner and notification target. The
manager starts the services found at startup and starts, restarts or stops one
when a user connects or disconnects their Gmail.
"""

from __future__ import annotations

import threading
from typing import Any, Callable


class GmailManager:
    """Owns the per-user `EmailService` instances for one server process."""

    def __init__(self, accounts: Any, build_service: Callable[[str], Any],
                 log: Callable[[str], None] | None = None) -> None:
        self.accounts = accounts
        self.build_service = build_service
        self.log = log or (lambda message: print(message, flush=True))
        self._lock = threading.Lock()
        self._services: dict[str, Any] = {}
        self._closed = False

    def start_connected(self) -> list[str]:
        """Start a poller for every mailbox already connected on disk."""
        started: list[str] = []
        for user_id in self.accounts.connected_users():
            if self.start_user(user_id):
                started.append(user_id)
        return started

    def start_user(self, user_id: str) -> bool:
        """Start (or restart) one user's poller. False when not connected."""
        if not self.accounts.connected(user_id):
            return False
        with self._lock:
            old = self._services.pop(user_id, None)
        if old is not None:
            old.stop()
        if self._closed:
            return False
        try:
            service = self.build_service(user_id)
        except Exception as exc:  # noqa: BLE001 - one mailbox must not stop the server
            self.log(f"gmail: could not start polling for {user_id}: "
                     f"{type(exc).__name__}: {exc}")
            return False
        service.start()
        with self._lock:
            if self._closed:
                service.stop()
                return False
            self._services[user_id] = service
        self.log(f"gmail: polling {self.accounts.email(user_id) or user_id} "
                 f"for {user_id}")
        return True

    def stop_user(self, user_id: str) -> None:
        with self._lock:
            service = self._services.pop(user_id, None)
        if service is not None:
            service.stop()

    def disconnect(self, user_id: str) -> bool:
        """Stop this user's poller and delete their stored mailbox token."""
        self.stop_user(user_id)
        return self.accounts.disconnect(user_id)

    def services(self) -> list[Any]:
        with self._lock:
            return list(self._services.values())

    def stop_all(self) -> None:
        with self._lock:
            self._closed = True
            services = list(self._services.values())
            self._services.clear()
        for service in services:
            service.stop()
