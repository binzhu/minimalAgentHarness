"""A conversation and where its transcript lives.

Today the answer to "where" is "in this process's memory, and nowhere else".
That is a deliberate property, not an oversight — but it is also the one thing
that has to change for chat history across a restart, several chats in one
server, or one chat per account.

So the transcript gets a seam now, while it is still a no-op:

* `TranscriptStore` is two methods, `load(chat_id)` and `save(chat_id, messages)`.
* `NullTranscriptStore` is the default: load nothing, save nothing, live in RAM.
* `Conversation` is an agent plus its id plus its store. It does not know about
  HTTP, leases or events, so a future `ChatRegistry` can keep several of them
  and hand each to its own `Session`.

A server that wants history across restarts passes a JSON-file store; one that
wants accounts passes a store keyed by account. Neither needs to touch the
harness, the server, or this file's callers.
"""

from __future__ import annotations

from typing import Any, Protocol

from .harness import Agent


class TranscriptStore(Protocol):
    """Durable (or not) storage for one conversation's messages."""

    def load(self, chat_id: str) -> list[dict]: ...

    def save(self, chat_id: str, messages: list[dict]) -> None: ...


class NullTranscriptStore:
    """The default: the transcript *is* the process's memory."""

    def load(self, chat_id: str) -> list[dict]:  # noqa: ARG002 - interface shape
        return []

    def save(self, chat_id: str, messages: list[dict]) -> None:  # noqa: ARG002
        return None


class Conversation:
    """One agent, one chat id, one place its messages are kept."""

    def __init__(self, agent: Agent, chat_id: str = "default",
                 store: TranscriptStore | None = None) -> None:
        self.agent = agent
        self.id = chat_id
        self.store = store or NullTranscriptStore()
        restored: list[dict[str, Any]] = self.store.load(chat_id)
        if restored:
            # A copy, so a store that hands out its own list cannot be mutated
            # by the agent loop appending to it.
            agent.messages = [dict(message) for message in restored]

    @property
    def messages(self) -> list[dict]:
        return self.agent.messages

    def reset(self) -> None:
        self.agent.messages.clear()
        self.save()

    def save(self) -> None:
        """Persist the current transcript. Idempotent, and cheap when null."""
        self.store.save(self.id, self.agent.messages)
