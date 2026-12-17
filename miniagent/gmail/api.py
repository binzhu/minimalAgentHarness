"""Gmail REST calls over plain TLS, no SDK.

Only the calls this feature needs: the mailbox profile (its historyId), the
history list (new messages since a cursor), a message list (the fallback when
the history cursor has expired), one message and one attachment's bytes. Every
failure becomes a
`GmailError`; an expired or unknown history cursor is a distinct
`HistoryExpired`, so the caller can fall back without guessing from the text.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
TIMEOUT = 20.0


class GmailError(RuntimeError):
    """A Gmail API call failed."""


class GmailUnauthorized(GmailError):
    """Gmail refused the access token with 401."""


class HistoryExpired(GmailError):
    """The stored historyId is too old (Gmail keeps about seven days)."""


class MessageNotFound(GmailError):
    """The message itself is gone (deleted, trashed, or expired).

    Permanent, unlike a transient failure: retrying will never succeed, so
    the caller should drop the message instead of stalling the poll.
    """


def profile(access_token: str) -> dict:
    return _get(f"{BASE}/profile", access_token)


def history(access_token: str, start_history_id: str,
            page_token: str | None = None) -> dict:
    params = {"startHistoryId": str(start_history_id),
              "historyTypes": "messageAdded"}
    if page_token:
        params["pageToken"] = page_token
    return _get(f"{BASE}/history?{urllib.parse.urlencode(params)}",
                access_token, expired_ok=True)


def list_messages(access_token: str, query: str = "in:inbox",
                  max_results: int = 50,
                  page_token: str | None = None) -> dict:
    params = {"q": query, "maxResults": str(max_results)}
    if page_token:
        params["pageToken"] = page_token
    return _get(f"{BASE}/messages?{urllib.parse.urlencode(params)}", access_token)


def get_message(access_token: str, message_id: str) -> dict:
    safe = urllib.parse.quote(str(message_id), safe="")
    return _get(f"{BASE}/messages/{safe}?format=full", access_token)


def get_attachment(access_token: str, message_id: str,
                   attachment_id: str) -> dict:
    """The base64url data of one attachment part of a message."""
    safe_message = urllib.parse.quote(str(message_id), safe="")
    safe_attachment = urllib.parse.quote(str(attachment_id), safe="")
    return _get(
        f"{BASE}/messages/{safe_message}/attachments/{safe_attachment}",
        access_token,
    )


def _get(url: str, access_token: str, expired_ok: bool = False) -> dict:
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {access_token}",
                 "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = _detail(exc)
        if exc.code == 404:
            if expired_ok:
                raise HistoryExpired(f"Gmail history expired: {detail}") from None
            raise MessageNotFound(f"Gmail answered 404: {detail}") from None
        if exc.code == 401:
            raise GmailUnauthorized(f"Gmail refused the access token: {detail}") from None
        raise GmailError(f"Gmail answered {exc.code}: {detail}") from None
    except (urllib.error.URLError, OSError) as exc:
        raise GmailError(f"could not reach Gmail: {exc}") from exc
    except ValueError as exc:
        raise GmailError(f"Gmail sent something that is not JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise GmailError("Gmail sent JSON that is not an object")
    return payload


class GmailClient:
    """The calls the email service makes, asking for a token on each call.

    The token getter is `GmailTokenStore.access_token`, so an expired access
    token is refreshed once and the same call continues. Tests pass a fake
    client with these four methods instead.
    """

    def __init__(self, token_getter: Callable[[], str],
                 reset_token: Callable[[], None] | None = None) -> None:
        self._token = token_getter
        self._reset = reset_token

    def _call(self, fn: Callable[[str], dict]) -> dict:
        """Call Gmail; on a 401, force a refresh and try once more."""
        try:
            return fn(self._token())
        except GmailUnauthorized:
            if self._reset is None:
                raise
            self._reset()
            return fn(self._token())

    def profile(self) -> dict:
        return self._call(profile)

    def history(self, start_history_id: str,
                page_token: str | None = None) -> dict:
        return self._call(
            lambda token: history(token, start_history_id, page_token))

    def list_messages(self, query: str = "in:inbox",
                      max_results: int = 50) -> dict:
        return self._call(
            lambda token: list_messages(token, query, max_results))

    def get_message(self, message_id: str) -> dict:
        return self._call(lambda token: get_message(token, message_id))

    def get_attachment(self, message_id: str, attachment_id: str) -> dict:
        return self._call(
            lambda token: get_attachment(token, message_id, attachment_id))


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
        error = payload.get("error")
        if isinstance(error, dict) and error.get("message"):
            return str(error["message"])[:200]
        if error:
            return str(error)[:200]
    return raw.strip()[:200] or "no details"
