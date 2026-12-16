"""Read a whole chat for knowledge extraction.

A chat's record is split across the archive (older compaction segments) and the
live transcript file (the newest sealed segment plus the live window). The
newest segment deliberately appears in both, so the reader combines them and
deduplicates by message identity. The result is oldest-first and independent of
whether the chat is currently loaded into a session.
"""

from __future__ import annotations

from ..agent.archive import Archive
from ..knowledge.history import message_key
from ..log import log
from .chats import owner_of
from .conversation import FileTranscriptStore
from .userdata import UserData

_ROLES = {"user", "assistant", "tool"}


def read_chat_history(userdata: UserData, chat_id: str) -> list[dict]:
    """Every usable transcript message for one chat, oldest-first."""
    owner = owner_of(chat_id)
    combined: list[dict] = []
    try:
        combined.extend(Archive(userdata.memory(chat_id)).messages())
    except Exception as exc:  # noqa: BLE001 - an unreadable archive is not fatal
        log(f"knowledge: could not read archive for {chat_id}: "
            f"{type(exc).__name__}: {exc}")
    try:
        state = FileTranscriptStore(userdata.transcripts(owner)).load_state(chat_id)
    except Exception as exc:  # noqa: BLE001 - fall back to the archive
        log(f"knowledge: could not read transcript for {chat_id}: "
            f"{type(exc).__name__}: {exc}")
        state = None
    if state is not None:
        combined.extend(state[0])

    seen: set[str] = set()
    messages: list[dict] = []
    for message in combined:
        if not isinstance(message, dict):
            continue
        if message.get("failed") or message.get("role") not in _ROLES:
            continue
        key = message_key(message)
        if key in seen:
            continue
        seen.add(key)
        messages.append(message)
    return messages


__all__ = ["read_chat_history"]
