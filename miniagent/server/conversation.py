"""A conversation and where its transcript lives.

* `TranscriptStore` is two methods, `load(chat_id)` and `save(chat_id, messages)`.
* `NullTranscriptStore` is the default: load nothing, save nothing, live in RAM.
* `FileTranscriptStore` is one JSON file per chat — the server's answer, so a
  conversation survives a restart.
* `Conversation` is an agent plus its id plus its store. It does not know about
  HTTP, leases, events or context windows, so a `ChatRegistry` can keep several
  of them and hand each to its own `Session`.

A server that wants accounts passes a store keyed by account instead; nothing
else has to move, because the agent, the loop and the session only ever see
"messages" and "the thing that keeps them".
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Protocol

from ..agent.compaction import is_summary
from ..agent.harness import Agent


def active_window(messages: list[dict]) -> list[dict]:
    """The transcript messages: everything except the system prompt and summaries.

    The system prompt and a summary are *context*, not record: the system
    message is the policy and the date, and a summary is synthetic (the real
    one is the file under `summaries/`). Both are stripped here, so the file is
    the transcript and never the context, and a summary never enters the record.
    """
    return [message for message in messages
            if message.get("role") != "system" and not is_summary(message)]


class TranscriptStore(Protocol):
    """Durable (or not) storage for one conversation's messages."""

    def load(self, chat_id: str) -> list[dict]: ...

    def save(self, chat_id: str, messages: list[dict], seal: int = 0,
             base_seq: int | None = None) -> None: ...


class NullTranscriptStore:
    """The default: the transcript *is* the process's memory."""

    def load(self, chat_id: str) -> list[dict]:  # noqa: ARG002 - interface shape
        return []

    def load_state(self, chat_id: str):  # noqa: ARG002
        return None

    def save(self, chat_id: str, messages: list[dict], seal: int = 0,  # noqa: ARG002
             base_seq: int | None = None) -> None:
        return None


class FileTranscriptStore:
    """One JSON file per chat: a conversation that outlives the process.

    Written whole, at the end of every turn, to a temporary file that is then
    renamed into place — so a crash mid-write leaves the previous transcript
    intact instead of a truncated one that cannot be loaded.

    Because the save happens only after a turn *finished*, a stored transcript
    is always a valid conversation: no assistant message is left waiting for a
    tool result that never arrived. That is exactly the property a reloading
    model server needs, and the reason the session persists per turn rather
    than per message.

    Only message dicts are stored. Attachments are ids in those dicts, and the
    bytes stay in the upload store, so history costs kilobytes rather than
    megabytes of base64.

            The file holds the **newest sealed segment plus the live window**, and
        `seal`, the number of those messages that are behind the model's
        window. Older sealed messages live in the archive segments only, so a
        long chat does not keep its whole history twice. `base_seq` names the
        archive segment at the front of the file; the page scrolls back from
        `base_seq - 1`. A file written before this format (versions 1 and 2) is
        handled on load: version 1 has no `seal` (active window only, head in
        the segments), version 2 has the whole record.
    """

    VERSION = 3

    def __init__(self, directory: Path | str) -> None:
        self.dir = Path(directory)

    def path(self, chat_id: str) -> Path:
        return self.dir / f"{_slug(chat_id)}.json"

    def load_state(self, chat_id: str) -> tuple[list[dict], int | None, int | None] | None:
        """The stored messages, their seal and their first segment, or nothing.

        `None` for the seal means the file predates it: the messages are the
        active window only, with the head in the sealed segments. `None` for
        the base segment means the file holds the whole record (version 2), not
        just the newest segment. An unreadable file loads as empty — the
        conversation is lost, which is bad, but refusing to boot over it is
        worse.
        """
        try:
            payload = json.loads(self.path(chat_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        messages = payload.get("messages") if isinstance(payload, dict) else None
        if not isinstance(messages, list):
            return None
        clean = [
            message for message in messages
            if isinstance(message, dict) and isinstance(message.get("role"), str)
        ]
        if not clean:
            return None
        seal = payload.get("seal") if isinstance(payload, dict) else None
        seal = seal if isinstance(seal, int) and not isinstance(seal, bool) else None
        base = payload.get("base_seq") if isinstance(payload, dict) else None
        base = base if isinstance(base, int) and not isinstance(base, bool) and base > 0 else None
        return clean, seal, base

    def load(self, chat_id: str) -> list[dict]:
        """Just the stored messages (newest segment + window, or older formats)."""
        state = self.load_state(chat_id)
        return state[0] if state else []

    def save(self, chat_id: str, messages: list[dict], seal: int = 0,
             base_seq: int | None = None) -> None:
        path = self.path(chat_id)
        if not messages:
            # An empty transcript means the chat was reset: the file is now
            # the only copy of a conversation nobody can reach, so drop it.
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": self.VERSION,
            "chat_id": chat_id,
            "saved_at": time.time(),
            # How many of these messages are behind the model's window. The
            # file keeps only the newest sealed segment plus the window; older
            # sealed messages are in the archive.
            "seal": max(0, int(seal)),
            "base_seq": base_seq,
            "messages": messages,
        }
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        # Atomic on POSIX: a reader sees the old file or the new one, never a
        # half-written one.
        os.replace(temp, path)


# A chat id names a file, so it may not be a path: no separators, no `..`.
_SLUG = re.compile(r"[^A-Za-z0-9._-]+")


def _slug(chat_id: str) -> str:
    return _SLUG.sub("-", (chat_id or "").strip())[:64] or "default"


class Conversation:
    """One agent, one chat id, one place its messages are kept."""

    def __init__(self, agent: Agent, chat_id: str = "default",
                 store: TranscriptStore | None = None) -> None:
        self.agent = agent
        self.id = chat_id
        self.store = store or NullTranscriptStore()
        # The record as this process holds it, system prompt and summaries
        # excluded. Version 3 files hold the newest sealed segment plus the live
        # window, not the whole history; `seal` counts the messages at its front
        # that are no longer in the model's window, and `base_seq` names the
        # archive segment they came from. `base_seq` is None when the whole
        # record is present (an older file, or a chat with nothing sealed).
        # `legacy` marks a version-1 file that holds only the window, with the
        # head in sealed segments — `Session` rebuilds the record from them.
        self.record: list[dict] = []
        self.seal = 0
        self.base_seq: int | None = None
        self.legacy = False
        loader = getattr(self.store, "load_state", None)
        state = loader(chat_id) if loader is not None else None
        if state is not None:
            restored, seal, base_seq = state
            if seal is None:
                self.legacy = True
                self.record = [dict(message) for message in restored]
            else:
                self.record = [dict(message) for message in restored]
                self.seal = max(0, min(int(seal), len(self.record)))
                self.base_seq = base_seq
            # A copy, so a store that hands out its own list cannot be mutated
            # by the agent loop appending to it. These messages go to the
            # agent; `Session` prepends the system prompt and sets
            # `context_start` from `self.seal`, so the model's window is
            # right, and the archive supplies the rest for scroll-back.
            agent.messages = [dict(message) for message in self.record]

    @property
    def messages(self) -> list[dict]:
        return self.agent.messages

    def reset(self) -> None:
        self.agent.messages.clear()
        self.agent.summary = None
        self.agent.context_start = 0
        self.record = []
        self.seal = 0
        self.base_seq = None
        self.legacy = False
        self.save()

    def attachment_ids(self) -> list[str]:
        """Every attachment id this transcript still refers to.

        The upload store uses this to keep the bytes of a restored chat and
        drop everything a previous process left behind.
        """
        ids: list[str] = []
        for message in self.agent.messages:
            content = message.get("content")
            if not isinstance(content, list):
                continue
            for part in content:
                if isinstance(part, dict) and part.get("type") in {"image", "file"}:
                    value = part.get("id")
                    if isinstance(value, str):
                        ids.append(value)
        return ids

    def save(self, keep: int | None = None, base_seq: int | None = None) -> None:
        """Persist the live window plus the newest sealed segment.

        `context_start` indexes `agent.messages`, whose first message is the
        system prompt, so the record index is one less. `keep` is how many
        sealed messages to write ahead of the window: the newest archive
        segment's length. When it covers the whole sealed part, the file holds
        the whole record and `base_seq` is not written. An empty record means
        the chat was reset, and `FileTranscriptStore` drops the file.
        """
        record = active_window(self.agent.messages)
        seal = max(0, self.agent.context_start - 1)
        seal = min(seal, len(record))
        start = 0
        if keep is not None and 0 < keep < seal:
            start = seal - keep
            record = record[start:]
            seal = keep
        if start:
            # The file no longer holds these messages, so the running process
            # drops them too: one shape for the page, before and after reload.
            # They stay in the archive and are served by scroll-back.
            system = self.agent.messages[:1]
            if system and system[0].get("role") != "system":
                system = []
            self.agent.messages = [dict(message) for message in system + record]
            self.agent.context_start = len(system) + seal
        self.record = record
        self.seal = seal
        self.base_seq = base_seq if start else None
        self.store.save(self.id, record, seal, self.base_seq)
