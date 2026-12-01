"""Who is using the agent: a user list, and the logins that name one.

Sign-in is a dummy for now: the login page lists the users in `users.json` and
picking one mints an opaque token, kept in an HttpOnly cookie. There is no
password, because there is nothing to protect yet — the page is a stand-in.

The seams a real identity provider needs are already the seams here:

* `UserStore.upsert` records an identity a callback hands over, keyed by the id
  the server will use for the transcript and the uploads directory,
* `LoginStore.create` starts a session for any user id,

so replacing the picker with Google's redirect changes the login routes, not
the stores. The bearer token is separate on purpose: `agentctl` is the
operator's door, not a user's, and keeps working whichever account is signed
in on the web page.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import time
from pathlib import Path

COOKIE_NAME = "miniagent_session"

# How long a login lasts before the page asks again. Long enough that a phone
# opened from the home screen is not signing in every morning.
SESSION_TTL = 30 * 24 * 3600

# Who is in a brand-new `users.json`. Demo identities, not accounts: they exist
# so the login page has something to show before an OAuth app is configured.
DEMO_USERS = [
    {"id": "alice", "name": "Alice", "email": "alice@example.com", "provider": "demo"},
    {"id": "bob", "name": "Bob", "email": "bob@example.com", "provider": "demo"},
]

# A user id becomes a transcript filename and an uploads directory, so it may
# not be a path: no separators, no dots, no empty string.
USER_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class UserStore:
    """The users a login page may pick from, kept in one JSON file."""

    VERSION = 1

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._users: list[dict] = []
        self._load()

    def _load(self) -> None:
        """Read the file, or seed it. A broken file is never fatal.

        Unlike the prompt and tool files, this one is written by the server
        (and later by an OAuth callback), so an unreadable copy is recoverable
        state, not a configuration error worth refusing to boot over. It is
        still reported by the caller through the seeded users appearing.
        """
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        users = payload.get("users") if isinstance(payload, dict) else None
        cleaned = [_clean(user) for user in users or [] if isinstance(user, dict)]
        self._users = [user for user in cleaned if user is not None]
        if not self._users:
            self._users = [dict(user) for user in DEMO_USERS]
            self._save()

    def all(self) -> list[dict]:
        return [dict(user) for user in self._users]

    def get(self, user_id: str | None) -> dict | None:
        """The user behind an id, or `None` — which is also how a deleted
        account's cookie stops working."""
        if not user_id:
            return None
        for user in self._users:
            if user["id"] == user_id:
                return dict(user)
        return None

    def upsert(self, user: dict) -> dict:
        """Add a user or replace the matching id.

        This is the one call an OAuth callback needs: the provider's stable
        subject id is the user id, so signing in again finds the same
        transcript and the same uploads.
        """
        cleaned = _clean(user)
        if cleaned is None:
            raise ValueError("a user needs an id like 'alice' and a name")
        for index, existing in enumerate(self._users):
            if existing["id"] == cleaned["id"]:
                self._users[index] = cleaned
                break
        else:
            self._users.append(cleaned)
        self._save()
        return dict(cleaned)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION, "users": self._users}
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        os.replace(temp, self.path)


def _clean(user: dict) -> dict | None:
    """Normalise one record, or reject it. Ids are never guessed."""
    user_id = str(user.get("id") or "").strip().lower()
    name = str(user.get("name") or "").strip()
    # `default` is the operator's conversation behind the bearer token; a user
    # with the same id would share that transcript.
    if not USER_ID.match(user_id) or user_id == "default" or not name:
        return None
    email = str(user.get("email") or "").strip()
    provider = str(user.get("provider") or "demo").strip().lower()
    return {
        "id": user_id,
        "name": name[:120],
        "email": email[:200],
        "provider": provider[:40],
    }


class LoginStore:
    """Opaque cookie tokens, each naming one user id.

    Tokens are random, not signed: revoking one is deleting a key here, and
    the cookie holds no identity a client could edit. They are written to disk
    so a server restart does not sign every phone out.
    """

    VERSION = 1

    def __init__(self, path: Path | str, ttl: float = SESSION_TTL) -> None:
        self.path = Path(path)
        self.ttl = ttl
        self._tokens: dict[str, dict] = {}
        self._load()

    def create(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        self._tokens[token] = {"user_id": user_id, "created": now}
        self._prune(now)
        self._save()
        return token

    def user_id(self, token: str | None) -> str | None:
        if not token:
            return None
        entry = self._tokens.get(token)
        if entry is None:
            return None
        if time.time() - float(entry.get("created") or 0) > self.ttl:
            self.drop(token)
            return None
        return str(entry.get("user_id") or "") or None

    def drop(self, token: str | None) -> None:
        if token and self._tokens.pop(token, None) is not None:
            self._save()

    def _prune(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        expired = [token for token, entry in self._tokens.items()
                   if now - float(entry.get("created") or 0) > self.ttl]
        for token in expired:
            self._tokens.pop(token, None)

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        tokens = payload.get("sessions") if isinstance(payload, dict) else None
        if not isinstance(tokens, dict):
            return
        self._tokens = {
            token: {"user_id": str(entry.get("user_id") or ""),
                    "created": float(entry.get("created") or 0)}
            for token, entry in tokens.items()
            if isinstance(entry, dict) and entry.get("user_id")
        }
        self._prune()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION, "sessions": self._tokens}
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(temp, 0o600)
        os.replace(temp, self.path)
