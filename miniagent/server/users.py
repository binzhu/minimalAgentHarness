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

    def __init__(self, path: Path | str,
                 seed: list[dict] | None = None) -> None:
        self.path = Path(path)
        # A server with Google sign-in seeds nothing: the demo users exist to
        # give the picker something to show, and that picker is closed there.
        self._seed = [dict(user) for user in
                      (DEMO_USERS if seed is None else seed)]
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
        if not self._users and self._seed:
            self._users = [dict(user) for user in self._seed]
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

    def resolve(self, provider: str, subject: str = "", email: str = "",
                verified: bool = False) -> dict | None:
        """The account a provider identity belongs to, or `None` if there is none.

        This is the whole sign-in policy, in one place: an identity may *enter*
        an account, never create one. Google's `sub` is the narrowest key, the
        verified email is the wider one — a row added by hand has no `sub` until
        that person's first sign-in — and an email Google has not verified is
        not a key at all, because then anyone could claim a row by editing a
        profile.
        """
        return (self.by_subject(subject, provider)
                or (self.by_email(email) if verified else None))

    def by_subject(self, subject: str, provider: str = "") -> dict | None:
        """The user already linked to a provider's own id for this person.

        Google's `sub` is the narrowest key there is, but it is stable only per
        OAuth client: recreating the client gives the same person a new one, so
        it is the first thing tried, not the only thing.
        """
        wanted = (subject or "").strip()
        if not wanted:
            return None
        wanted_provider = (provider or "").strip().lower()
        for user in self._users:
            if str(user.get("subject") or "").strip() != wanted:
                continue
            if wanted_provider and user.get("provider") != wanted_provider:
                continue
            return dict(user)
        return None

    def by_email(self, email: str) -> dict | None:
        """The user already recorded under this email, if any.

        A provider hands over an identity, not an id this server chose. Matching
        an existing row by its (provider-verified) email keeps that row's id —
        and therefore its transcript — instead of making a second account for
        the same person when the picker gives way to Google.
        """
        wanted = (email or "").strip().lower()
        if not wanted:
            return None
        for user in self._users:
            if str(user.get("email") or "").strip().lower() == wanted:
                return dict(user)
        return None

    def upsert(self, user: dict) -> dict:
        """Add a user or replace the matching id.

        This is the one call an OAuth callback needs. The id is this server's
        own key — it names the transcript and the uploads directory — so the
        callback resolves an existing row with `by_subject`/`by_email` first
        and keeps its id, rather than adopting the provider's.
        """
        cleaned = _clean(user)
        if cleaned is None:
            raise ValueError("a user needs an id like 'alice' and a name")
        for index, existing in enumerate(self._users):
            if existing["id"] == cleaned["id"]:
                # A provider profile knows only the sign-in fields; `admin`,
                # `maxContext` and `reasoning_effort` are operator-set state
                # that lives beside
                # them. A whole-record replacement would silently erase both
                # on every sign-in — the wipe the 2026-12-14 users.json lost
                # its flags to — so they are carried over unless the incoming
                # record explicitly carries them.
                for field in ("admin", "maxContext", "reasoning_effort",
                              "welcome"):
                    if field not in cleaned and field in existing:
                        cleaned[field] = existing[field]
                self._users[index] = cleaned
                break
        else:
            self._users.append(cleaned)
        self._save()
        return dict(cleaned)

    def delete(self, user_id: str) -> bool:
        """Remove the row with this id; `True` if one was removed."""
        wanted = str(user_id or "").strip().lower()
        remaining = [user for user in self._users if user["id"] != wanted]
        if len(remaining) == len(self._users):
            return False
        self._users = remaining
        self._save()
        return True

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
    # `operator` is the bearer token's conversation. A user with this id
    # would share that transcript.
    if not USER_ID.match(user_id) or user_id == "operator" or not name:
        return None
    email = str(user.get("email") or "").strip()
    provider = str(user.get("provider") or "demo").strip().lower()
    # The provider's own id for this person (Google's `sub`), recorded the
    # first time they sign in. Empty for a demo or hand-added row, which is
    # why email is kept as the second way back to the same row.
    subject = str(user.get("subject") or "").strip()
    record = {
        "id": user_id,
        "name": name[:120],
        "email": email[:200],
        "provider": provider[:40],
        "subject": subject[:255],
    }
    # How much context this person's session plans against. A number is the
    # window itself — compaction fires at 80% of it, like --context-tokens —
    # and "max" asks the model server what it reports at session start. Absent
    # keeps the server's budget, and 0 turns compaction off for this user.
    # A malformed value is dropped rather than rejecting the row: this file is
    # server-written state, and hiding someone from the login page over a typo
    # in an optional setting would be worse than falling back to the default.
    wanted = user.get("maxContext")
    if isinstance(wanted, str) and wanted.strip().lower() == "max":
        record["maxContext"] = "max"
    elif isinstance(wanted, int) and not isinstance(wanted, bool) and wanted >= 0:
        record["maxContext"] = wanted
    # Welcome messages sent in order at the first sign-in. A list of plain
    # strings; `{name}` in a message is replaced by the user's name. Onboarding
    # runs once (see `users/<id>/onboarding.json`), so the list stays here. A
    # malformed value is dropped, like `maxContext` above.
    welcome = user.get("welcome")
    if isinstance(welcome, list):
        messages = [str(item).strip() for item in welcome
                    if isinstance(item, str) and item.strip()]
        if messages:
            record["welcome"] = [message[:4000] for message in messages[:20]]
    # Optional role flag: `true` marks a user who may read and write across
    # the shared folders (see the server's /doc routes). Absent or false is
    # the default; a non-boolean value is dropped, like `maxContext` above.
    if user.get("admin") is True:
        record["admin"] = True
    # Per-user reasoning level, overriding the server's
    # `server.reasoning_effort` for this person's sessions. Same treatment
    # as `maxContext` above: a valid level is kept, anything else is dropped
    # rather than rejecting the row. Snake case to match the config flag it
    # mirrors (2026-12-14 decision), not the camelCase neighbours.
    wanted_effort = user.get("reasoning_effort")
    if isinstance(wanted_effort, str) and \
            wanted_effort.strip().lower() in ("off", "low", "high", "xhigh"):
        record["reasoning_effort"] = wanted_effort.strip().lower()
    return record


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
