"""Per-user behavior prompt under `users/<user>/user_prompt.md`.

The file holds preferences about how the assistant should behave with that
user (tone, length, format). It is not for facts, appointments or other user
data; those live in knowledge, records and reminders.

The main chat's system prompt appends the file's text on every request through
`Agent.system_prompt_extra`, so an edit by the agent takes effect on the next
model step without rewriting the stored transcript.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ..config import UserPromptSettings
from ..log import log

FILENAME = "user_prompt.md"
HEADER = ("[User preferences for this user — how you should behave. "
          "Not facts about the user.]")
TRUNCATED = "\n... [truncated]"


def prompt_path(userdata: Any, user_id: str) -> Path:
    """The file this user's behavior preferences live in."""
    return userdata.user_prompt(user_id)


def read_user_prompt(path: Path, max_chars: int) -> str:
    """Read the file, trimmed and capped. Missing or empty means no block."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        log(f"user_prompt: cannot read {path}: {exc}")
        return ""
    text = text.strip()
    if len(text) > max_chars:
        text = text[:max_chars].rstrip() + TRUNCATED
    return text


def behavior_block(path: Path, settings: UserPromptSettings) -> str | None:
    """The labelled system-prompt block, or None when disabled or empty."""
    if not settings.enabled:
        return None
    text = read_user_prompt(path, settings.max_chars)
    if not text:
        return None
    return f"{HEADER}\n{text}"


def prompt_extra(userdata: Any, user_id: str,
                 settings: UserPromptSettings) -> Callable[[], str | None]:
    """A live system-prompt extra for one user's chat."""
    path = prompt_path(userdata, user_id)

    def load() -> str | None:
        return behavior_block(path, settings)

    return load


__all__ = ["FILENAME", "HEADER", "behavior_block", "prompt_extra",
           "prompt_path", "read_user_prompt"]
