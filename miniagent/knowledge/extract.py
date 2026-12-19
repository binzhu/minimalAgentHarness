"""Turn a stretch of conversation into candidate knowledge entries.

One model call over a rendered transcript or summary, parsed tolerantly into
the small entry shape `KnowledgeStore.write()` accepts. The prompt is fixed and
asks for at most N concise entries, or an empty list when nothing durable was
said. No files are touched here; this module only talks to a provider.
"""

from __future__ import annotations

import json
import re
import threading
from typing import Any

from .store import KINDS, MAX_TEXT_CHARS

INSTRUCTION = (
    "You extract durable knowledge from a conversation transcript for an "
    "assistant's long-term memory. Save only things worth knowing in future "
    "chats: stable facts about the user, their household, devices, projects, "
    "accounts, places; lasting preferences; decisions made; and lessons or "
    "gotchas learned the hard way. Keep exact numbers, dates, units, names, "
    "paths and identifiers. Do not save transient chatter, one-off questions, "
    "raw tool output, secrets, passwords or tokens, or anything uncertain. "
    "Do not extract values or events that change or repeat over time "
    "(measurements like weight or height, maintenance done, illness, project "
    "status); those belong to the records store, not knowledge.\n\n"
    "Reply with a JSON array only (no prose, no code fence). Each item:\n"
    '{"kind": "fact|preference|decision|lesson", "topic": "short-label", '
    '"key": "entity.attribute (optional stable handle)", '
    '"text": "one concise sentence", '
    '"value": null, "unit": null, "as_of": null, '
    '"explicit": false, "group": null}\n\n'
    "Set explicit=true only when the user directly asked to remember something. "
    "Use value/unit/as_of for numbers and time-bound facts when they apply. "
    "An empty array is the right answer when nothing durable was said."
)

GROUP_INSTRUCTION = (
    "Some notes belong to a shared group, not only to this user. Available "
    "groups: {groups}. Set \"group\" to a group name only when the fact is "
    "meant for everyone in that group (shared household facts, plans, "
    "decisions, devices or preferences that apply to the group). Keep the "
    "fact personal (group null) when it is private to the user or the user "
    "did not say it is shared. Never invent a group name."
)

_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*|\s*```$")
_EXTRACT_LOCK = threading.Lock()

_MEMORY = re.compile(
    r"\b(?:remember|don'?t forget|do not forget|note that|keep in mind|"
    r"make a note|from now on|always|never|i prefer|i hate|i decided|"
    r"we decided|let'?s go with|decision|agreed)\b", re.I)
_PERSONAL = re.compile(
    r"\b(?:i am|i'?m|i live|i work|i use|i have|i own|we live|we work|"
    r"we use|we have|we own|my \w+ (?:is|are)|our \w+ (?:is|are))\b", re.I)
_CORRECTION = re.compile(
    r"\b(?:actually|correction|no,|instead|not .+ but)\b", re.I)
_NUMBER = re.compile(
    r"(?:\$\s?\d|\b\d[\d,.]*\s*(?:gb|mb|tb|kb|ft|mi|km|kg|lb|lbs|%|"
    r"percent|months?|days?|weeks?|years?|hours?|minutes?)\b|"
    r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"a few|couple)\s+(?:months?|days?|weeks?|years?|hours?|minutes?)\b|"
    r"\b\d{4}-\d{1,2}-\d{1,2}\b|\b\d{1,2}/\d{1,2}/\d{2,4}\b)", re.I)


def should_extract(messages: list[dict]) -> bool:
    """Cheap deterministic gate before spending a model call.

    Looks only at the user-authored text of the turn: an explicit memory
    directive, a correction, a personal/stable statement, a lasting decision,
    or a number/date/unit worth keeping. The session adds a periodic sweep so
    quiet facts still get a pass.
    """
    parts: list[str] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("failed"):
            continue
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
    text = "\n".join(parts).strip()
    if len(text) < 2:
        return False
    return bool(_MEMORY.search(text) or _PERSONAL.search(text)
                or _CORRECTION.search(text) or _NUMBER.search(text))


def render_messages(messages: list[dict], *, max_chars: int = 12000,
                    per_message_chars: int = 2000) -> str:
    """Render transcript messages into plain labelled text, capped."""
    lines: list[str] = []
    for message in messages:
        if not isinstance(message, dict) or message.get("failed"):
            continue
        role = message.get("role")
        if role not in {"user", "assistant", "tool"}:
            continue
        content = message.get("content")
        if isinstance(content, list):
            pieces: list[str] = []
            for part in content:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "text":
                    pieces.append(str(part.get("text") or ""))
                elif part.get("type") == "image":
                    pieces.append("[image]")
                elif part.get("type") == "file":
                    pieces.append(f"[file {part.get('name') or ''}]".strip())
            text = "\n".join(pieces)
        else:
            text = str(content or "")
        calls = message.get("tool_calls") or []
        if calls:
            names = []
            for call in calls:
                fn = (call.get("function") or {}) if isinstance(call, dict) else {}
                names.append(str(fn.get("name") or "tool"))
            text = (text + "\n" if text else "") + f"[tool call: {', '.join(names)}]"
        text = text.strip()
        if not text:
            continue
        if len(text) > per_message_chars:
            text = text[: per_message_chars - 1].rstrip() + "…"
        label = {"user": "User", "assistant": "Assistant", "tool": "Tool"}[role]
        lines.append(f"{label}: {text}")

    kept: list[str] = []
    used = 0
    for line in reversed(lines):
        if used + len(line) + 2 > max_chars and kept:
            break
        kept.append(line)
        used += len(line) + 2
    kept.reverse()
    return "\n\n".join(kept)


def complete_locked(provider: Any, *args: Any, **kwargs: Any) -> Any:
    """One background model call under the extraction/verification lock.

    Shared by extraction and weekly verification so the two never talk to the
    provider at the same time.
    """
    with _EXTRACT_LOCK:
        return provider.complete(*args, **kwargs)


def complete_json(provider: Any, system: str, user: str) -> str:
    """One serialized background model call; returns the raw reply text."""
    result = complete_locked(
        provider,
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": user}],
        tools=[],
    )
    raw = getattr(result, "content", None)
    if raw is None and isinstance(result, dict):
        raw = result.get("content")
    return str(raw or "")


def extract(provider: Any, text: str, *, max_entries: int = 5,
            label: str = "Conversation segment",
            groups: tuple[str, ...] = ()) -> list[dict]:
    """One provider call; returns validated candidates (possibly empty)."""
    body = text.strip()
    if not body:
        return []
    system = INSTRUCTION
    if groups:
        system += "\n\n" + GROUP_INSTRUCTION.format(
            groups=", ".join(sorted(groups)))
    prompt = f"{label}:\n\n{body}"
    raw = complete_json(provider, system, prompt)
    return parse_candidates(raw, max_entries=max_entries)


def extract_messages(provider: Any, messages: list[dict], *,
                     summary: str | None = None,
                     max_entries: int = 5) -> list[dict]:
    text = render_messages(messages)
    if summary and summary.strip():
        summary_text = summary.strip()
        if len(summary_text) > 2000:
            summary_text = summary_text[:1999].rstrip() + "…"
        if text:
            text += "\n\n"
        text += f"Summary of this stretch:\n{summary_text}"
    return extract(provider, text, max_entries=max_entries,
                   label="Conversation stretch (newest last)")


def parse_candidates(raw: str, *, max_entries: int = 5) -> list[dict]:
    """Tolerantly pull a JSON array of entries out of a model reply."""
    text = _FENCE.sub("", raw.strip()).strip()
    value = _load_json(text)
    if value is None:
        array_text = _find_array(text)
        if array_text is None:
            return []
        value = _load_json(array_text)
    if isinstance(value, dict):
        for key in ("entries", "knowledge", "items", "facts"):
            if isinstance(value.get(key), list):
                value = value[key]
                break
    if not isinstance(value, list):
        return []

    out: list[dict] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("kind") or "fact").strip().lower()
        if kind not in KINDS:
            continue
        text_value = " ".join(str(item.get("text") or "").split())
        if len(text_value) < 4:
            continue
        if len(text_value) > MAX_TEXT_CHARS:
            text_value = text_value[: MAX_TEXT_CHARS - 1].rstrip() + "…"
        normal = text_value.lower()
        if normal in seen:
            continue
        seen.add(normal)
        topic = " ".join(str(item.get("topic") or "general").lower().split())[:60] or "general"
        candidate: dict[str, Any] = {
            "kind": kind,
            "topic": topic,
            "text": text_value,
        }
        key = item.get("key")
        if isinstance(key, str) and key.strip():
            candidate["key"] = key.strip()
        value_field = item.get("value")
        if value_field not in (None, ""):
            if not isinstance(value_field, (str, int, float, bool)):
                value_field = str(value_field)
            candidate["value"] = value_field
        unit = item.get("unit")
        if isinstance(unit, str) and unit.strip():
            candidate["unit"] = unit.strip()
        as_of = item.get("as_of")
        if isinstance(as_of, str) and as_of.strip():
            candidate["as_of"] = as_of.strip()
        if item.get("explicit") is True:
            candidate["explicit"] = True
        group = item.get("group")
        if isinstance(group, str) and group.strip():
            candidate["group"] = group.strip().lower()
        out.append(candidate)
        if len(out) >= max(0, int(max_entries)):
            break
    return out


def _load_json(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _find_array(text: str) -> str | None:
    """The first balanced [...] block, respecting JSON strings and escapes."""
    start = text.find("[")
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
        elif char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return text[start: index + 1]
    return None


__all__ = ["INSTRUCTION", "complete_json", "complete_locked", "extract",
           "extract_messages", "parse_candidates", "render_messages",
           "should_extract"]
