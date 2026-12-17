"""Search one mailbox with a Gmail query and format short results.

One job: run a Gmail search (`messages.list` with `q`), load each matching
message, clean its body and return compact text for a tool result. No tokens
or state here; the caller supplies a client and the limits.
"""

from __future__ import annotations

from typing import Any

from .api import MessageNotFound
from .attachments import human_size, list_attachments
from .clean import clean_text
from .message import parse_message


def search_mail(client: Any, query: str, *, max_results: int = 5,
                body_chars: int = 400) -> str:
    """Search `query` in the mailbox and return a readable list."""
    text = " ".join(str(query or "").split())
    if not text:
        raise ValueError("query must not be empty")
    limit = max(1, int(max_results))
    excerpt = max(0, int(body_chars))
    listing = client.list_messages(query=text, max_results=limit)
    messages = listing.get("messages") if isinstance(listing, dict) else None
    ids = [str(item["id"]) for item in (messages or [])
           if isinstance(item, dict) and item.get("id")]
    if not ids:
        return f'No messages match: {text}'
    lines = [f'{len(ids)} message(s) for "{text}":']
    shown = 0
    for message_id in ids[:limit]:
        try:
            raw = client.get_message(message_id)
            email = parse_message(raw)
        except MessageNotFound:
            continue
        shown += 1
        when = (email.date.strftime("%Y-%m-%d %H:%M") if email.date
                else email.date_text or "unknown date")
        subject = email.subject or "(no subject)"
        sender = email.sender or "(no sender)"
        lines.append(f"[{shown}] {when} | {sender} | {subject}")
        lines.append(f"    id: {email.id}")
        notes = list_attachments(raw)
        if notes:
            names = ", ".join(
                f"{item.filename} ({human_size(item.size)})"
                for item in notes[:5])
            if len(notes) > 5:
                names += f", +{len(notes) - 5} more"
            lines.append(
                f"    attachments: {names} (use gmail_attachment with this "
                f"message id to list or download)")
        if excerpt:
            body = clean_text(email.body, is_html=email.is_html,
                              max_chars=excerpt)
            if body:
                lines.append("    " + body.replace("\n", "\n    "))
            else:
                lines.append("    (no text body)")
    if shown == 0:
        return f"No readable messages for: {text}"
    if len(ids) >= limit:
        lines.append(
            f"(limit {limit} reached; narrow the query or raise max_results)")
    return "\n".join(lines)
