"""Scratch rig: a turn that hits `max_steps`, through a real Session.

Run:  python3 scratch/step_limit_repro.py

The fake model asks for one tool call on every step and writes a little text
first, so the turn ends on a tool result with partial text in the transcript.
It checks that the turn is kept, that the explanation is the last message, that
a reload shows both, and that the next turn is still a transcript the provider
accepts.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.conversation import Conversation, FileTranscriptStore
from miniagent.harness import Agent
from miniagent.providers import AssistantMessage, ToolCall
from miniagent.session import Session, STEP_LIMIT_NOTICE
from miniagent.tools import Tool, Toolbox

MAX_STEPS = 12


class FakeProvider:
    model = "test"

    def __init__(self) -> None:
        self.calls = 0
        self.mode = "tools"
        self.seen_tool_results = 0

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        self.calls += 1
        if self.mode == "answer":
            return AssistantMessage(content="finished after the limit")
        self.seen_tool_results = sum(
            1 for message in messages if message.get("role") == "tool"
        )
        return AssistantMessage(
            content=f"Working, step {self.calls}.",
            tool_calls=[ToolCall(f"call_{self.calls}", "tick",
                                 json.dumps({"n": self.calls}))],
        )


def drain(sub) -> list[dict]:
    events, _ = sub.next_batch(0.2)
    while True:
        more, _ = sub.next_batch(0.05)
        if not more:
            return events
        events.extend(more)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="step-limit-repro-"))
    transcripts = FileTranscriptStore(root / "transcripts")
    provider = FakeProvider()
    toolbox = Toolbox(root / "workspace")
    toolbox.register(Tool("tick", "Do one unit of work.",
                          {"type": "object", "properties": {}},
                          lambda n=None, **_: f"ticked {n}"))
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=MAX_STEPS)
    conversation = Conversation(agent, "test", transcripts)
    session = Session(agent, conversation=conversation)

    failures: list[str] = []
    sub = session.subscribe(session.events.seq)
    assert session.start_turn("do a long job")["ok"]
    session.wait_idle(60)
    events = drain(sub)
    session.unsubscribe(sub)

    turn_end = [e for e in events if e.get("event") == "turn_end"]
    stops = [e for e in events if e.get("event") == "stop"]
    notice = STEP_LIMIT_NOTICE.format(steps=MAX_STEPS)

    if not turn_end:
        failures.append("no turn_end event")
    else:
        end = turn_end[0]
        print(f"turn_end ok={end['ok']} reason={end['stop_reason']} "
              f"steps={end['steps']}")
        if end["stop_reason"] != "max_steps":
            failures.append("stop_reason is not max_steps")
        if not end["ok"]:
            failures.append("turn_end is not ok, so the page would re-read")
        if end["steps"] != MAX_STEPS:
            failures.append("step count is wrong")
    if not stops:
        failures.append("no stop event")
    elif stops[0].get("reason") != "max_steps":
        failures.append("stop event reason is wrong")

    messages = agent.messages
    print(f"record: {len(messages)} messages; last role="
          f"{messages[-1].get('role') if messages else None}")
    if not any(m.get("role") == "user" for m in messages):
        failures.append("the user message was dropped")
    partial = [m for m in messages if m.get("role") == "assistant"
               and str(m.get("content", "")).startswith("Working, step")]
    if not partial:
        failures.append("the partial response was dropped")
    else:
        print(f"partial assistant messages kept: {len(partial)}; "
              f"first={partial[0]['content']!r}")
    if messages[-1].get("content") != notice:
        failures.append("the explanation is not the last message")
    else:
        print(f"last message: {notice!r}")
    if messages[-2].get("role") != "tool":
        failures.append("the turn did not end on a tool result before the notice")

    # What the page reads after a reload.
    page = session.transcript()["messages"]
    if not page or page[-1].get("content") != notice:
        failures.append("the reloaded transcript has no explanation")
    if len(page) != len(messages) - 1:  # the page has no system message
        failures.append("the reloaded transcript lost messages")

    # The next turn must still be a transcript the provider accepts.
    provider.mode = "answer"
    sub = session.subscribe(session.events.seq)
    assert session.start_turn("continue")["ok"]
    session.wait_idle(60)
    events = drain(sub)
    session.unsubscribe(sub)
    ended = [e for e in events if e.get("event") == "turn_end"]
    if not ended or ended[0]["stop_reason"] != "final_answer":
        failures.append("the turn after the limit did not finish normally")
    else:
        print("next turn: final_answer, ok="
              f"{ended[0]['ok']}")

    reloaded_agent = Agent(provider=provider, toolbox=toolbox,
                           system_prompt="You are a test agent.",
                           max_steps=MAX_STEPS)
    rebuilt = Session(reloaded_agent,
                      conversation=Conversation(reloaded_agent, "test",
                                                transcripts))
    if not rebuilt.agent.messages or \
            rebuilt.agent.messages[-1].get("content") != "finished after the limit":
        failures.append("reload: the second turn is missing")
    if not any(m.get("content") == notice for m in rebuilt.agent.messages):
        failures.append("reload: the explanation is missing")
    print(f"reload: {len(rebuilt.agent.messages)} messages, last="
          f"{str(rebuilt.agent.messages[-1].get('content'))[:40]!r}")

    shutil.rmtree(root, ignore_errors=True)
    if failures:
        for failure in failures:
            print("FAIL:", failure)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
