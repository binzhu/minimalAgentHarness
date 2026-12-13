"""Scratch check: a failed turn stays in the transcript, never reaches the model.

Run: python3 scratch/failed_turn_check.py

Builds a Session over a FileTranscriptStore with a fake provider that raises
mid-turn (ProviderError), then asserts:

1. The failed turn's messages (user + any partial work) AND the appended
   error-note assistant message survive in the in-memory record, in the
   store's saved copy, and after a reload from the store file — each flagged
   `failed`.
2. `Agent._wire_messages()` output excludes every flagged message: no user
   text, no note text.
3. `Agent.context_report()` (the token count / `status` source) excludes
   them, measured against a control agent with the same history and no
   failed turn.
4. The next successful turn's wire messages (what the provider actually
   receives) contain none of the failed turn's content.
5. Compaction never summarises them: a Compactor whose provider inspects the
   briefing sees none of the failed turn's text in the summarise request.
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.compaction import Compactor
from miniagent.conversation import Conversation, FileTranscriptStore
from miniagent.harness import Agent
from miniagent.providers import AssistantMessage, ProviderError
from miniagent.session import Session
from miniagent.tools import Toolbox


class FlakyProvider:
    """Answers turn 1, raises on turn 2, answers turn 3."""

    model = "scratch"

    def __init__(self) -> None:
        self.calls = 0
        self.wire_seen: list[list[dict]] = []

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        self.calls += 1
        self.wire_seen.append(messages)
        if self.calls == 1:
            return AssistantMessage(content="first answer")
        if self.calls == 2:
            raise ProviderError("socket exploded mid-turn")
        return AssistantMessage(content="third answer")


class RecordingCompactorProvider:
    """A summariser that records the briefing it was asked to rewrite."""

    model = "scratch"

    def __init__(self) -> None:
        self.briefings: list[str] = []

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        self.briefings.append(json.dumps(messages))
        return AssistantMessage(content="- the goal; decided things")


def wait_for_turn(session: Session, timeout: float = 10.0) -> None:
    deadline = time.time() + timeout
    while session.busy and time.time() < deadline:
        time.sleep(0.01)
    assert not session.busy, "turn did not finish"


def main() -> int:
    provider = FlakyProvider()
    box = Toolbox(Path(tempfile.mkdtemp(prefix="failed-turn-")))
    agent = Agent(provider=provider, toolbox=box, system_prompt="scratch",
                  max_steps=3)

    with tempfile.TemporaryDirectory() as tmp:
        store = FileTranscriptStore(Path(tmp))
        conversation = Conversation(agent, chat_id="scratch", store=store)
        session = Session(agent, conversation=conversation)

        # Turn 1: a good turn, so the record has something before the failure.
        session.start_turn("hello")
        wait_for_turn(session)
        assert agent.messages[-1]["content"] == "first answer", agent.messages

        # Turn 2: the provider raises. The turn's messages must be kept.
        session.start_turn("do the thing")
        wait_for_turn(session)

        record = agent.messages
        failed = [m for m in record if m.get("failed")]
        # The provider raised before answering, so the failed turn is the
        # user message plus the appended note: both flagged.
        assert len(failed) == 2, (
            f"expected user + note flagged failed (2), got {len(failed)}: "
            f"{record}")
        assert any(m.get("role") == "user"
                   and m.get("content") == "do the thing"
                   and m.get("failed") for m in record), record
        note = failed[-1]
        assert note["role"] == "assistant" and note["failed"]
        assert "socket exploded mid-turn" in note["content"], note

        # (a) the store holds the failed turn.
        saved = store.load("scratch")
        assert any(m.get("role") == "user"
                   and m.get("content") == "do the thing"
                   and m.get("failed") for m in saved), saved
        assert any(m.get("failed") and "socket exploded" in str(m.get("content"))
                   for m in saved), saved

        # Reload from the store: the flags survive the round trip.
        reloaded_agent = Agent(provider=provider, toolbox=box,
                               system_prompt="scratch")
        Conversation(reloaded_agent, chat_id="scratch", store=store)
        assert any(m.get("failed") for m in reloaded_agent.messages), \
            reloaded_agent.messages

        # (b) wire messages exclude the failed turn entirely.
        wire = agent._wire_messages()
        assert not any(m.get("content") == "do the thing" for m in wire), wire
        assert not any("socket exploded" in str(m.get("content")) for m in wire), wire
        assert any(m.get("content") == "first answer" for m in wire), wire
        assert not any(m.get("failed") for m in wire), wire

        # (c) the context report excludes them: same history, no failure,
        #     must count the same tokens.
        control = Agent(provider=provider, toolbox=box,
                        system_prompt="scratch",
                        messages=[dict(m) for m in agent.messages])
        control.messages = [dict(m) for m in agent.messages
                            if not m.get("failed")]
        control.context_start = agent.context_start
        failed_report = agent.context_report()
        control_report = control.context_report()
        assert failed_report.tokens == control_report.tokens, (
            f"failed turn counted: {failed_report.tokens} vs "
            f"{control_report.tokens}")
        assert not any("do the thing" in str(m.get("content"))
                       for m in agent.context_messages())

        # Turn 3: the next turn continues, and its wire messages carry none
        # of the failed turn.
        session.start_turn("try again")
        wait_for_turn(session)
        last_wire = provider.wire_seen[-1]
        assert not any(m.get("content") == "do the thing" for m in last_wire), \
            last_wire
        assert not any("socket exploded" in str(m.get("content"))
                       for m in last_wire), last_wire
        assert any(m.get("content") == "try again" for m in last_wire), \
            last_wire
        assert any(m.get("content") == "third answer"
                   for m in agent.messages), agent.messages

        # The transcript view (what a reload draws) still includes the failed
        # turn: the record keeps everything.
        view = session.transcript()
        assert any(m.get("content") == "do the thing"
                   for m in view["messages"]), view["messages"]

        # (d) compaction never summarises a failed turn.
        comp_provider = RecordingCompactorProvider()
        compactor = Compactor(comp_provider, limit_tokens=200,
                              threshold=0.5, keep_tail=2)
        session.compactor = compactor
        # Force a compaction over the stored record (which holds the failed
        # turn in its middle) by calling the compactor directly the way the
        # session does.
        result = compactor.compact(agent.messages,
                                   start=agent.context_start)
        assert result is not None, "compaction should have something to do"
        briefing = comp_provider.briefings[0]
        assert "do the thing" not in briefing, briefing
        assert "socket exploded" not in briefing, briefing
        # The note is flagged failed, so it is skipped from the summary too.
        assert "did not finish" not in briefing, briefing

    print("OK: failed turn kept in transcript/store/reload/transcript(), "
          "excluded from wire, context_report, and compaction")
    return 0


if __name__ == "__main__":
    sys.exit(main())