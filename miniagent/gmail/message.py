"""One Gmail message JSON, reduced to the parts triage needs.

Gmail sends the body as base64url inside a tree of MIME parts. The helpers
here pick the plain-text part when there is one (falling back to HTML), decode
it, and keep the headers as both a friendly set of fields and a lowercased
lookup map. Nothing in this module decides what to do with the message.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any


@dataclass(frozen=True)
class Email:
    """The useful parts of one message from `users.messages.get`."""

    id: str
    thread_id: str
    sender: str
    recipients: str
    subject: str
    date: datetime | None
    date_text: str
    body: str
    is_html: bool
    labels: tuple[str, ...] = ()
    headers: dict[str, str] = field(default_factory=dict)

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.strip().lower(), default)


def parse_message(payload: dict[str, Any]) -> Email:
    """Turn one Gmail message JSON object into an `Email`."""
    if not isinstance(payload, dict) or not payload.get("id"):
        raise ValueError("not a Gmail message object")
    body = payload.get("payload") if isinstance(payload.get("payload"), dict) else {}
    headers = _headers(body)
    text, is_html = _body_text(body)
    date = _parse_date(headers.get("date", ""), payload.get("internalDate"))
    labels = payload.get("labelIds")
    return Email(
        id=str(payload.get("id") or ""),
        thread_id=str(payload.get("threadId") or payload.get("id") or ""),
        sender=_one_line(headers.get("from", "")),
        recipients=_one_line(headers.get("to", "")),
        subject=_one_line(headers.get("subject", "")),
        date=date,
        date_text=headers.get("date", ""),
        body=text,
        is_html=is_html,
        labels=tuple(str(label) for label in labels) if isinstance(labels, list) else (),
        headers=headers,
    )


def _one_line(value: str) -> str:
    return " ".join(str(value or "").split())


def _headers(part: dict[str, Any]) -> dict[str, str]:
    found: dict[str, str] = {}
    for item in part.get("headers") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip().lower()
        if name and name not in found:
            found[name] = str(item.get("value") or "")
    return found


def _body_text(part: dict[str, Any]) -> tuple[str, bool]:
    """Prefer `text/plain`; fall back to `text/html`. Returns (text, is_html)."""
    plain: list[str] = []
    html: list[str] = []
    _collect(part, plain, html)
    if plain:
        return "\n".join(chunk for chunk in plain if chunk), False
    if html:
        return "\n".join(chunk for chunk in html if chunk), True
    return "", False


def _collect(part: dict[str, Any], plain: list[str], html: list[str]) -> None:
    mime = str(part.get("mimeType") or "").lower()
    data = ((part.get("body") or {}) if isinstance(part.get("body"), dict)
            else {}).get("data")
    if isinstance(data, str) and data:
        decoded = _decode(data)
        if mime == "text/plain":
            plain.append(decoded)
        elif mime == "text/html":
            html.append(decoded)
    for child in part.get("parts") or []:
        if isinstance(child, dict):
            _collect(child, plain, html)


def _decode(data: str) -> str:
    raw = data.strip().replace("-", "+").replace("_", "/")
    raw += "=" * (-len(raw) % 4)
    try:
        return base64.b64decode(raw).decode("utf-8", "replace")
    except (ValueError, TypeError):
        return ""


def _parse_date(header: str, internal: object) -> datetime | None:
    if header:
        try:
            parsed = parsedate_to_datetime(header)
            if parsed is not None:
                return parsed.astimezone() if parsed.tzinfo else parsed
        except (TypeError, ValueError, OverflowError):
            pass
    try:
        millis = int(str(internal))
        return datetime.fromtimestamp(millis / 1000.0)
    except (TypeError, ValueError, OSError, OverflowError):
        return None
