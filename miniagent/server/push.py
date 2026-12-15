"""Web push: which devices asked to be told, and the one call that tells them.

Subscriptions live in `runtime/push.json`, keyed by user, in the same
load/save/lock shape as `users.py`: a person has a phone, a laptop and two
browser profiles, and each one is its own subscription. The file is
server-written state — a broken copy is recovered from, never fatal.

The VAPID key pair is generated on first run into `runtime/vapid.json`
(gitignored, like the rest of `.miniagent/`): a family install should not need
a certificate step before notifications work. The keys only ever sign the
server's own push requests.

Delivery is best effort, matching cron's "skips not queues" philosophy:
`notify` hands the work to a daemon thread and returns at once; every failure
is logged and forgotten. The one exception that is not forgotten is a
subscription the push service answers with 404/410 — it is gone for good, so
it is deleted on the spot instead of being retried forever.
"""

from __future__ import annotations

import base64
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from cryptography.hazmat.primitives import serialization

from ..log import log

# A subscription endpoint is a URL the push service owns; anything else (or
# anything not https) is not one a browser would have handed us.
MAX_ENDPOINT = 2000

# How long the push service keeps a notification for a device that is not
# connected right now. pywebpush defaults to 0 (drop at once), which loses
# messages while a phone sleeps; one day is long enough for any retry.
PUSH_TTL = 86400


class PushStore:
    """Browser push subscriptions per user, kept in one JSON file.

    Shape: `{"version": 1, "users": {"alice": [{"sub": {...}, "added_at": ...}]}}`.
    A re-subscribe from a device that already has one replaces it in place, so
    the list never grows with reloaded tabs.
    """

    VERSION = 1

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._users: dict[str, list[dict]] = {}
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
        users = payload.get("users") if isinstance(payload, dict) else None
        cleaned: dict[str, list[dict]] = {}
        if isinstance(users, dict):
            for user_id, entries in users.items():
                if not isinstance(user_id, str) or not isinstance(entries, list):
                    continue
                subs = [dict(entry) for entry in entries if isinstance(entry, dict)
                        and isinstance(entry.get("sub"), dict)]
                if subs:
                    cleaned[user_id] = subs
        self._users = cleaned

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION, "users": self._users}
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        os.replace(temp, self.path)

    def add(self, user_id: str, sub: dict) -> bool:
        """Store one subscription. Returns `False` when it is not a shape
        worth storing (no https endpoint, no keys); an endpoint already
        stored is replaced, so re-subscribing never stacks duplicates.
        """
        if not _valid_sub(sub):
            return False
        with self._lock:
            entries = self._users.setdefault(user_id, [])
            for index, entry in enumerate(entries):
                if entry.get("sub", {}).get("endpoint") == sub["endpoint"]:
                    entries[index] = {"sub": dict(sub), "added_at": entry.get("added_at", time.time())}
                    break
            else:
                entries.append({"sub": dict(sub), "added_at": time.time()})
            self._save()
            return True

    def remove(self, user_id: str, endpoint: str) -> bool:
        """Drop one subscription by endpoint. `True` when one was removed."""
        with self._lock:
            entries = self._users.get(user_id) or []
            kept = [entry for entry in entries
                    if entry.get("sub", {}).get("endpoint") != endpoint]
            if len(kept) == len(entries):
                return False
            self._users[user_id] = kept
            if not kept:
                self._users.pop(user_id, None)
            self._save()
            return True

    def for_user(self, user_id: str) -> list[dict]:
        """The subscription dicts for one user (copies), oldest first."""
        with self._lock:
            return [dict(entry.get("sub", {}))
                    for entry in (self._users.get(user_id) or [])
                    if isinstance(entry.get("sub"), dict)]

    def subscribed(self, user_id: str) -> bool:
        """Whether this user has at least one subscription stored."""
        with self._lock:
            return bool(self._users.get(user_id))


def _valid_sub(sub: object) -> bool:
    """Does this look like a browser's PushSubscription JSON?"""
    if not isinstance(sub, dict):
        return False
    endpoint = sub.get("endpoint")
    if not isinstance(endpoint, str) or not endpoint.startswith("https://"):
        return False
    if len(endpoint) > MAX_ENDPOINT:
        return False
    keys = sub.get("keys")
    return isinstance(keys, dict) and all(
        isinstance(keys.get(name), str) and keys.get(name) for name in ("p256dh", "auth"))


class PushSender:
    """Send push notifications to every subscription a user has stored.

    `webpush` and `claims` are injectable so tests never reach the network:
    `webpush` is called the way pywebpush is (`webpush(sub, data=..., ...)`),
    and `claims` supplies the VAPID `sub` claim.
    """

    def __init__(self, store: PushStore, vapid_path: Path | str,
                 webpush: Callable[..., Any] | None = None,
                 claims: Callable[[str], dict] | None = None) -> None:
        self.store = store
        self.vapid_path = Path(vapid_path)
        self._webpush = webpush
        self._claims = claims or (lambda user_id: {"sub": "mailto:push@localhost"})
        self._lock = threading.Lock()
        self._keys: dict | None = None

    # -- VAPID keys ---------------------------------------------------------- #

    def keys(self) -> dict:
        """The key pair, generated on first call and kept in `runtime/vapid.json`."""
        with self._lock:
            if self._keys is not None:
                return dict(self._keys)
            self._keys = self._load_or_generate()
            return dict(self._keys)

    def public_key(self) -> str | None:
        try:
            return self.keys().get("public") or None
        except Exception as exc:  # noqa: BLE001 - a bad key file must not 500 the route
            log(f"push: cannot load VAPID keys: {type(exc).__name__}: {exc}")
            return None

    def _load_or_generate(self) -> dict:
        try:
            payload = json.loads(self.vapid_path.read_text(encoding="utf-8"))
            if (isinstance(payload, dict)
                    and str(payload.get("public") or "")
                    and str(payload.get("private") or "")):
                return {"public": str(payload["public"]),
                        "private": str(payload["private"])}
        except (OSError, ValueError):
            pass
        vapid = _make_vapid()
        keys = {"public": _b64(vapid.public_key.public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)),
            "private": _b64(vapid.private_key.private_numbers().private_value.to_bytes(32, "big"))}
        self.vapid_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.vapid_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(keys, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        return keys

    def _private_key(self) -> Any:
        """A Vapid object for signing, rebuilt from the stored key."""
        from py_vapid import Vapid

        keys = self.keys()
        return Vapid(private_key=_private_key_from_raw(_unpadded(keys["private"])))

    # -- sending --------------------------------------------------------------- #

    def notify(self, user_id: str, title: str, body: str = "", url: str = "/",
               tag: str | None = None) -> None:
        """Fire and forget: one background thread per notification.

        The caller (cron) must never block on a push service that is slow,
        unreachable, or lying. Failures are logged; a 404/410 prunes the
        dead subscription from the store on the spot.

        The payload carries the full message text; the banner itself shows
        only the icon and title (sw.js drops the body), so the text is there
        for a click handler to use, never a lock-screen preview. An empty
        body leaves the `body` key out of the payload entirely.
        """
        if not user_id:
            return
        subs = self.store.for_user(user_id)
        if not subs:
            return
        payload_dict: dict = {
            "title": title or "Franky",
            "url": url or "/",
            "tag": tag if tag is not None else f"franky-chat:{user_id}",
        }
        if body:
            payload_dict["body"] = body
        payload = json.dumps(payload_dict, ensure_ascii=False)
        thread = threading.Thread(target=self._send_all, args=(user_id, subs, payload),
                                  name="push", daemon=True)
        thread.start()

    def _send_all(self, user_id: str, subs: list[dict], payload: str) -> None:
        try:
            private_key = self._private_key()
        except Exception as exc:  # noqa: BLE001 - a broken key file skips this send
            log(f"push: cannot sign for {user_id}: {type(exc).__name__}: {exc}")
            return
        claims = self._claims(user_id)
        webpush = self._webpush or _real_webpush
        for sub in subs:
            try:
                webpush(sub, data=payload, vapid_private_key=private_key,
                        vapid_claims=claims, ttl=PUSH_TTL)
            except Exception as exc:  # noqa: BLE001 - best effort, per subscription
                if _is_gone(exc):
                    endpoint = sub.get("endpoint") if isinstance(sub, dict) else None
                    if endpoint and self.store.remove(user_id, endpoint):
                        log(f"push: pruned dead subscription for {user_id}")
                else:
                    log(f"push: send to {user_id} failed: {type(exc).__name__}: {exc}")
            else:
                log(f"push: sent to {user_id}")


def _is_gone(exc: BaseException) -> bool:
    """Did the push service say this subscription no longer exists?"""
    from pywebpush import WebPushException

    if isinstance(exc, WebPushException):
        return exc.status_code in (404, 410)
    return False


def _unpadded(raw: str) -> bytes:
    """The stored base64url key decoded back to bytes."""
    text = str(raw).strip().strip("=")
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _b64(raw: bytes) -> str:
    """Unpadded base64url, the form a browser's applicationServerKey uses."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _make_vapid() -> Any:
    """A fresh Vapid instance with a generated P-256 key pair."""
    from py_vapid import Vapid

    vapid = Vapid()
    vapid.generate_keys()
    return vapid


def _private_key_from_raw(raw: bytes) -> Any:
    """The `cryptography` private key behind a stored raw d value."""
    from cryptography.hazmat.primitives.asymmetric import ec

    return ec.derive_private_key(int.from_bytes(raw, "big"), ec.SECP256R1())


def _real_webpush(subscription_info: dict, **kwargs: Any) -> Any:
    """The one call to pywebpush, isolated so tests never import it."""
    from pywebpush import webpush

    return webpush(subscription_info, **kwargs)