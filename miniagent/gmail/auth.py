"""The mailbox's OAuth token, separate from the server's sign-in token.

Sign-in proves who a browser user is (`openid email profile`, online). Reading
a mailbox is a different grant: it needs the Gmail read-only scope and a
refresh token (`access_type=offline`), and it belongs to the mailbox, not to
whoever happened to sign in. Mixing the two would give every signed-in user
the mailbox or lose the refresh token on the next sign-in, so the token lives
in its own file per user, `users/<user>/gmail/token.json`, with mode 0600.

The client id and secret are the same Google OAuth client sign-in uses, from
the `google` block in `config/server.json`. Its registered redirect URI for
Gmail is the server's `/gmail/google` path, which must be listed in the Google
console beside the login URI.
"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable

from ..server.oauth import Client, OAuthError, challenge, new_state, new_verifier
from .api import TIMEOUT

GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SCOPES = f"{GMAIL_SCOPE} openid email"
TOKEN_URI = "https://oauth2.googleapis.com/token"

# How long before expiry a stored access token is refreshed, so a call never
# starts with a token that dies mid-request.
REFRESH_MARGIN = 120.0


def authorize_url(client: Client, redirect_uri: str, state: str,
                  verifier: str) -> str:
    """Google's consent page, asking for offline Gmail read access."""
    query = urllib.parse.urlencode({
        "client_id": client.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "code_challenge": challenge(verifier),
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
    })
    return f"{client.auth_uri}?{query}"


def exchange(client: Client, redirect_uri: str, code: str,
             verifier: str) -> dict:
    """Trade the authorization code for an access + refresh token."""
    return _post(client.token_uri, {
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    })


def refresh(client: Client, refresh_token: str) -> dict:
    """Get a new access token from the stored refresh token."""
    return _post(client.token_uri, {
        "client_id": client.client_id,
        "client_secret": client.client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    })


def _post(url: str, fields: dict[str, str]) -> dict:
    request = urllib.request.Request(
        url,
        data=urllib.parse.urlencode(fields).encode("ascii"),
        headers={"Content-Type": "application/x-www-form-urlencoded",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise OAuthError(f"Google answered {exc.code}: {_detail(exc)}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise OAuthError(f"could not reach Google: {exc}") from exc
    except ValueError as exc:
        raise OAuthError(f"Google sent something that is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise OAuthError("Google sent JSON that is not an object")
    if payload.get("error"):
        raise OAuthError(f"Google refused the token request: "
                         f"{payload.get('error_description') or payload['error']}")
    return payload


def _detail(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", "replace")
    except OSError:
        return "no details"
    try:
        payload = json.loads(raw)
    except ValueError:
        return raw.strip()[:200] or "no details"
    if isinstance(payload, dict):
        for key in ("error_description", "error", "message"):
            if payload.get(key):
                return str(payload[key])[:200]
    return raw.strip()[:200] or "no details"


class GmailTokenStore:
    """The mailbox token file: load, save (0600), and a usable access token.

    `refresh_fn` is injectable so tests never reach Google. A missing or broken
    file means "not connected" — the email service stays off, the server runs.
    """

    VERSION = 1

    def __init__(self, path: Path | str, client: Client | None = None,
                 refresh_fn: Callable[[Client, str], dict] | None = None) -> None:
        self.path = Path(path)
        self.client = client
        self._refresh = refresh_fn or refresh
        self._lock = threading.Lock()
        self._data: dict | None = self._load()

    # -- storage ------------------------------------------------------------- #

    def connected(self) -> bool:
        with self._lock:
            return bool(self._data and self._data.get("refresh_token"))

    def email(self) -> str:
        with self._lock:
            return str((self._data or {}).get("email") or "")

    def _load(self) -> dict | None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or not payload.get("refresh_token"):
            return None
        return dict(payload)

    def save(self, tokens: dict, email: str = "") -> None:
        """Store tokens from a code exchange or a refresh, mode 0600."""
        now = time.time()
        with self._lock:
            previous = self._data or {}
            refresh_token = (str(tokens.get("refresh_token") or "").strip()
                             or str(previous.get("refresh_token") or "").strip())
            if not refresh_token:
                raise OAuthError("Google returned no refresh token; "
                                 "revoke the app's access and connect again")
            expires_in = tokens.get("expires_in")
            data = {
                "version": self.VERSION,
                "refresh_token": refresh_token,
                "access_token": str(tokens.get("access_token") or ""),
                "expires_at": now + float(expires_in) if expires_in else 0.0,
                "email": email or str(previous.get("email") or ""),
                "updated_at": now,
            }
            self._write(data)
            self._data = data

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(data, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(temp, 0o600)
        os.replace(temp, self.path)

    # -- access -------------------------------------------------------------- #

    def access_token(self, now: float | None = None) -> str:
        """A currently valid access token, refreshing when needed."""
        now = time.time() if now is None else now
        with self._lock:
            data = self._data
            if not data:
                raise OAuthError("Gmail is not connected")
            token = str(data.get("access_token") or "")
            expires_at = float(data.get("expires_at") or 0)
            if token and now < expires_at - REFRESH_MARGIN:
                return token
            if self.client is None:
                raise OAuthError("no OAuth client to refresh the Gmail token")
            try:
                fresh = self._refresh(self.client, str(data["refresh_token"]))
            except OAuthError:
                raise
            except Exception as exc:  # noqa: BLE001 - one error type for callers
                raise OAuthError(f"could not refresh the Gmail token: {exc}") from exc
            expires_in = fresh.get("expires_in")
            data["access_token"] = str(fresh.get("access_token") or "")
            data["expires_at"] = now + float(expires_in) if expires_in else 0.0
            data["updated_at"] = now
            self._write(data)
            if not data["access_token"]:
                raise OAuthError("Google returned no access token")
            return data["access_token"]


def with_redirect(client: Client, redirect_uri: str) -> Client:
    """A copy of the client that uses the Gmail redirect URI."""
    return dataclasses.replace(client, redirect_uri=redirect_uri)


def new_flow() -> tuple[str, str]:
    return new_state(), new_verifier()
