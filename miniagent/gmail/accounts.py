"""Per-user Gmail tokens under `users/<user>/gmail/`.

Each signed-in user connects their own mailbox. The token file
(`users/<user>/gmail/token.json`), the poll cursor (`state.json`) and the route
state all belong to that user, so one mailbox can never read or notify for
another account. Old single-mailbox files and the old `.miniagent/gmail/`
folder move into the new layout once, on startup.
"""

from __future__ import annotations

import os
import re
import threading
from pathlib import Path
from typing import Callable

from .auth import GmailTokenStore

_SLOT = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class GmailAccounts:
    """The mailbox token store for every user, keyed by user id."""

    def __init__(self, root: Path | str, client=None,
                 refresh_fn: Callable | None = None,
                 legacy_token: Path | str | None = None,
                 legacy_state: Path | str | None = None,
                 legacy_user: str = "operator",
                 legacy_dir: Path | str | None = None) -> None:
        self.root = Path(root)
        self.client = client
        self._refresh = refresh_fn
        self._lock = threading.Lock()
        self._stores: dict[str, GmailTokenStore] = {}
        self._migrate(legacy_token, legacy_state, legacy_user)
        self._migrate_dir(legacy_dir)

    def _slot(self, user_id: str) -> str:
        key = str(user_id or "").strip()
        if not _SLOT.match(key):
            raise ValueError(f"invalid user id for Gmail: {user_id!r}")
        return key

    def token_path(self, user_id: str) -> Path:
        return self.root / self._slot(user_id) / "gmail" / "token.json"

    def state_path(self, user_id: str) -> Path:
        return self.root / self._slot(user_id) / "gmail" / "state.json"

    def _move(self, src: Path, dst: Path) -> None:
        try:
            if src.exists() and not dst.exists():
                dst.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dst)
        except OSError:
            pass  # a half-done move is harmless: the old file stays readable

    def _migrate(self, legacy_token, legacy_state, legacy_user: str) -> None:
        try:
            owner = self._slot(legacy_user)
        except ValueError:
            return
        if legacy_token:
            self._move(Path(legacy_token), self.token_path(owner))
        if legacy_state:
            self._move(Path(legacy_state), self.state_path(owner))

    def _migrate_dir(self, legacy_dir) -> None:
        if not legacy_dir:
            return
        folder = Path(legacy_dir)
        if not folder.is_dir():
            return
        try:
            files = list(folder.iterdir())
        except OSError:
            return
        for path in files:
            name = path.name
            if not path.is_file() or name.endswith(".tmp"):
                continue
            if name.endswith(".state.json"):
                user_id = name[:-len(".state.json")]
                if _SLOT.match(user_id):
                    self._move(path, self.state_path(user_id))
            elif name.endswith(".json"):
                user_id = name[:-len(".json")]
                if _SLOT.match(user_id):
                    self._move(path, self.token_path(user_id))
        try:
            folder.rmdir()
        except OSError:
            pass

    def store(self, user_id: str) -> GmailTokenStore:
        key = self._slot(user_id)
        with self._lock:
            store = self._stores.get(key)
            if store is None:
                store = GmailTokenStore(self.token_path(key), client=self.client,
                                        refresh_fn=self._refresh)
                self._stores[key] = store
            return store

    def connected(self, user_id: str) -> bool:
        try:
            return self.store(user_id).connected()
        except (ValueError, OSError):
            return False

    def email(self, user_id: str) -> str:
        try:
            return self.store(user_id).email() if self.connected(user_id) else ""
        except (ValueError, OSError):
            return ""

    def connected_users(self) -> list[str]:
        """Every user with a stored refresh token, in id order."""
        try:
            files = sorted(self.root.glob("*/gmail/token.json"))
        except OSError:
            return []
        users: list[str] = []
        for path in files:
            user_id = path.parent.parent.name
            if _SLOT.match(user_id) and self.connected(user_id):
                users.append(user_id)
        return sorted(users)

    def status(self, user_id: str) -> dict:
        connected = self.connected(user_id)
        needs_reconnect = False
        if connected:
            try:
                needs_reconnect = self.store(user_id).needs_reconnect()
            except (ValueError, OSError):
                needs_reconnect = False
        return {"configured": True,
                "connected": connected and not needs_reconnect,
                "needsReconnect": needs_reconnect,
                "email": self.email(user_id) if connected else ""}

    def disconnect(self, user_id: str) -> bool:
        """Forget the token for this user; keep the poll state for reconnect."""
        try:
            key = self._slot(user_id)
            path = self.token_path(key)
        except ValueError:
            return False
        with self._lock:
            self._stores.pop(key, None)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            return False
        return True
