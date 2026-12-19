"""Weekly re-check of stored knowledge against newer user messages.

An old entry goes stale when the user later says something that makes it no
longer true, but the new statement does not match the old entry's key or text.
The scheduled extraction writes the new statement as a separate entry and the
old entry stays active. This pass reads each active entry, gives the model the
user's newer messages as evidence, and supersedes the entry when the evidence
clearly contradicts it. Confirmed or unsupported entries are left unchanged.

This module has no scheduling and no chat access: it takes messages, a store
and optionally the verifier's tools, and returns counts. With a toolbox the
verifier can also search the web for external facts or actively check the
workspace for entries about the assistant itself (see `verify_agent.py`).
Without a toolbox it runs the plain newer-messages check.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from ..log import log
from .extract import complete_json, render_messages
from .history import message_time
from .store import KINDS, KnowledgeStore
from .verify_agent import verify_text

# Evidence is the newest user messages after the entry was written. A hard cap
# keeps one old entry from sending a whole chat to the model.
MAX_EVIDENCE_MESSAGES = 12
MAX_EVIDENCE_CHARS = 4000
PER_MESSAGE_CHARS = 600
# One weekly run checks at most this many entries per user, oldest first.
MAX_ENTRIES_PER_RUN = 100
MIN_TEXT_CHARS = 4

_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")

INSTRUCTION = (
    "You check one saved memory entry against newer messages from the user. "
    "Decide whether the newer messages confirm the entry, contradict it, or "
    "say nothing about it. Use contradicted only when the newer user messages "
    "clearly show the entry is no longer true. Reply with a JSON object only "
    "(no prose, no code fence):\n"
    '{"verdict": "confirmed|contradicted|no_evidence", '
    '"kind": "fact|preference|decision|lesson", "topic": "short-label", '
    '"text": "one concise sentence", "value": null, "unit": null, '
    '"as_of": null}\n'
    "For contradicted, give the corrected entry and keep the entry's kind, "
    "topic and key unless the correction changes them. Use empty text for "
    "confirmed and no_evidence."
)


def entry_time(entry: dict) -> float:
    """The entry's `updated` stamp as epoch seconds, or 0 when unreadable."""
    value = str(entry.get("updated") or "").strip()
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def newer_user_messages(messages: list[dict], after: float) -> list[dict]:
    """User messages newer than `after`, oldest first, capped for the prompt."""
    selected: list[dict] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("failed"):
            continue
        if message.get("role") != "user":
            continue
        stamp = message_time(message)
        if stamp is not None and stamp <= after:
            continue
        selected.append(message)
    if len(selected) > MAX_EVIDENCE_MESSAGES:
        selected = selected[-MAX_EVIDENCE_MESSAGES:]
    return selected


def evidence_for(entry: dict, messages: list[dict]) -> str:
    """Rendered newest user messages after the entry, or empty when none."""
    newer = newer_user_messages(messages, entry_time(entry))
    if not newer:
        return ""
    return render_messages(newer, max_chars=MAX_EVIDENCE_CHARS,
                           per_message_chars=PER_MESSAGE_CHARS)


def parse_verdict(raw: str) -> dict | None:
    """Pull one verdict object out of a model reply, tolerantly."""
    text = _FENCE.sub("", str(raw or "").strip()).strip()
    value = _load(text)
    if value is None:
        value = _load(_first_object(text))
    return value if isinstance(value, dict) else None


def verify_store(store: KnowledgeStore, provider: Any, messages: list[dict],
                 *, max_entries: int = MAX_ENTRIES_PER_RUN,
                 toolbox: Any | None = None, max_steps: int = 6) -> dict:
    """Re-check one user's active entries; supersede clear contradictions.

    With a `toolbox` every active entry is checked: the model may search the
    web for external facts or inspect the workspace for entries about the
    assistant itself. Without a toolbox only entries with newer user messages
    are checked, in one plain model call.
    """
    stats: dict[str, Any] = {
        "checked": 0, "updated": 0, "confirmed": 0, "skipped": 0,
        "failed": 0, "entries": [], "changes": [], "results": [],
    }
    if provider is None:
        return stats
    entries = sorted(store.entries(),
                     key=lambda entry: (entry.get("updated") or "",
                                        entry.get("id") or ""))
    for entry in entries[:max(0, int(max_entries))]:
        evidence = evidence_for(entry, messages)
        if not evidence and toolbox is None:
            stats["skipped"] += 1
            continue
        stats["checked"] += 1
        try:
            if toolbox is not None:
                raw = verify_text(provider, entry, evidence,
                                  toolbox=toolbox, max_steps=max_steps)
            else:
                raw = _check(provider, entry, evidence)
            verdict = parse_verdict(raw)
        except Exception as exc:  # noqa: BLE001 - keep the weekly pass going
            stats["failed"] += 1
            detail = f"{type(exc).__name__}: {exc}"
            stats["results"].append({
                "entry_id": entry.get("id"), "text": entry.get("text"),
                "verdict": "failed", "reason": detail, "applied": False,
            })
            log(f"knowledge: verify {entry.get('id')} failed: {detail}")
            continue
        if verdict is None:
            stats["failed"] += 1
            stats["results"].append({
                "entry_id": entry.get("id"), "text": entry.get("text"),
                "verdict": "failed", "reason": "no usable verdict",
                "applied": False,
            })
            log(f"knowledge: verify {entry.get('id')} gave no usable verdict")
            continue
        kind = str(verdict.get("verdict") or "").strip().lower()
        reason = " ".join(str(verdict.get("reason") or "").split())
        if kind == "confirmed":
            stats["confirmed"] += 1
            stats["results"].append({
                "entry_id": entry.get("id"), "text": entry.get("text"),
                "verdict": "confirmed", "reason": reason, "applied": False,
            })
            continue
        if kind != "contradicted":
            stats["results"].append({
                "entry_id": entry.get("id"), "text": entry.get("text"),
                "verdict": kind or "no_evidence", "reason": reason,
                "applied": False,
            })
            continue
        applied = _apply_verdict(store, entry, verdict)
        if applied is None:
            stats["results"].append({
                "entry_id": entry.get("id"), "text": entry.get("text"),
                "verdict": "contradicted", "reason": reason, "applied": False,
            })
            continue
        stats["updated"] += 1
        stats["entries"].append(applied["id"])
        change = {
            "old_id": entry.get("id"), "old_text": entry.get("text"),
            "new_id": applied["id"], "new_text": applied.get("text"),
            "reason": reason,
        }
        stats["changes"].append(change)
        stats["results"].append({
            "entry_id": entry.get("id"), "text": entry.get("text"),
            "verdict": "contradicted", "reason": reason, "applied": True,
            "new_id": applied["id"], "new_text": applied.get("text"),
        })
        why = f" ({reason})" if reason else ""
        log(f"knowledge: verify superseded {entry.get('id')} with "
            f"{applied['id']}{why}: {applied.get('text')}")
    return stats


def _check(provider: Any, entry: dict, evidence: str) -> str:
    prompt = (
        "Saved entry:\n"
        f"[{entry.get('id')}] kind={entry.get('kind')} "
        f"topic={entry.get('topic')} key={entry.get('key')} "
        f"as_of={entry.get('as_of')}\n"
        f"text: {entry.get('text')}\n\n"
        "Newer user messages (oldest first):\n"
        f"{evidence}"
    )
    return complete_json(provider, INSTRUCTION, prompt)


def _apply_verdict(store: KnowledgeStore, entry: dict,
                   verdict: dict) -> dict | None:
    text = " ".join(str(verdict.get("text") or "").split())
    if len(text) < MIN_TEXT_CHARS:
        return None
    kind = str(verdict.get("kind") or entry.get("kind") or "fact").lower()
    if kind not in KINDS:
        kind = entry.get("kind") if entry.get("kind") in KINDS else "fact"
    topic = str(verdict.get("topic") or entry.get("topic") or "general")
    written, action = store.write(
        kind, text, topic=topic, key=entry.get("key"),
        value=verdict.get("value"), unit=verdict.get("unit"),
        as_of=verdict.get("as_of"), chat_id=entry.get("chat_id"),
        source="verify", group=entry.get("group"),
    )
    return written if action == "superseded" else None


def _load(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _first_object(text: str) -> str | None:
    """The first balanced {...} block, respecting JSON strings and escapes."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start: index + 1]
    return None


__all__ = ["INSTRUCTION", "MAX_ENTRIES_PER_RUN", "entry_time", "evidence_for",
           "newer_user_messages", "parse_verdict", "verify_store"]
