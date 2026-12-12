"""Scratch rig: drive a real Session with a fake model and a small window.

Run:  python3 scratch/compact_repro.py [steps_per_turn] [bulk_chars]

It prints, after every turn, what the model sees (context), what the record
file holds, and what segments exist. It also prints every `compact` event, so
a missing notice is visible.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.archive import Archive
from miniagent.compaction import Compactor
from miniagent.conversation import Conversation, FileTranscriptStore, active_window
from miniagent.harness import Agent
from miniagent.providers import AssistantMessage, ToolCall
from miniagent.session import Session
from miniagent.tokenizer import counter_for
from miniagent.tools import Tool, Toolbox

LIMIT = 16384  # the small, usable window the bug shows up in


class FakeProvider:
    model = "test"

    def __init__(self, steps_per_turn: int, bulk_chars: int) -> None:
        self.steps_per_turn = steps_per_turn
        self.bulk_chars = bulk_chars
        self.summary_calls = 0
        self.answer_calls = 0

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        system = messages[0].get("content") if messages else ""
        if isinstance(system, str) and system.startswith("You are compacting"):
            self.summary_calls += 1
            return AssistantMessage(content="SUMMARY " + "s" * 300)
        self.answer_calls += 1
        # How many tool results came after the newest user message?
        after = 0
        for message in reversed(messages):
            if message.get("role") == "user":
                break
            if message.get("role") == "tool":
                after += 1
        if after < self.steps_per_turn:
            return AssistantMessage(
                content=None,
                tool_calls=[ToolCall(f"call_{self.answer_calls}", "bulk",
                                     json.dumps({"tag": f"{self.answer_calls}"}))],
            )
        return AssistantMessage(content=f"answer {self.answer_calls}")


def load_file(path: Path) -> list[dict]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text())
    return payload.get("messages", []) if isinstance(payload, dict) else payload


def segment_seqs(archive: Archive) -> list[int]:
    try:
        return sorted(int(p.name[:4]) for p in archive.archive_dir.glob("*.jsonl"))
    except OSError:
        return []


def segment_messages(archive: Archive) -> list[dict]:
    out: list[dict] = []
    for seq in segment_seqs(archive):
        page = archive._load(seq)
        if page:
            out.extend(page["messages"])
    return out


def drain(sub) -> list[dict]:
    events, gap = sub.next_batch(0.2)
    while events:
        more, gap = sub.next_batch(0.05)
        events.extend(more)
        if not more:
            break
    return events


def ids(messages: list[dict]) -> list[str]:
    out = []
    for message in messages:
        if message.get("role") == "user" and isinstance(message.get("content"), str):
            out.append("u:" + message["content"][:24])
        elif message.get("role") == "assistant" and message.get("content"):
            out.append("a:" + message["content"][:24])
    return out


def main() -> int:
    steps = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    bulk = int(sys.argv[2]) if len(sys.argv) > 2 else 20000
    root = Path(tempfile.mkdtemp(prefix="compact-repro-"))
    transcripts = FileTranscriptStore(root / "transcripts")
    archive = Archive(root / "memory" / "test", max_bytes=LIMIT * 6)
    provider = FakeProvider(steps, bulk)
    toolbox = Toolbox(root / "workspace", max_output=bulk + 1000)
    toolbox.register(Tool("bulk", "Return a lot of text.",
                          {"type": "object", "properties": {}},
                          lambda **_: "x" * bulk))
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=40)
    conversation = Conversation(agent, "test", transcripts)
    counter = counter_for(provider.model)
    overhead = counter.count(json.dumps(toolbox.schemas()))
    compactor = Compactor(provider, LIMIT, archive=archive,
                          overhead_tokens=overhead, counter=counter)
    session = Session(agent, conversation=conversation, compactor=compactor,
                      archive=archive)
    print(f"root {root}")
    print(f"window {LIMIT}  trigger {compactor.trigger_tokens}  "
          f"steps/turn {steps}  bulk {bulk}")
    print()

    for turn in range(1, 7):
        sub = session.subscribe(session.events.seq)
        result = session.start_turn(f"turn {turn}: " + "q" * (bulk // 2))
        if not result.get("ok"):
            print(f"turn {turn}: refused {result}")
            break
        session.wait_idle(120)
        events = drain(sub)
        session.unsubscribe(sub)

        compacts = [e for e in events if e.get("event") == "compact"]
        errors = [e for e in events if e.get("event") == "error"]
        turns = [e for e in events if e.get("event") == "turn_end"]
        context = agent.context_messages()
        report = agent.context_report()
        file_messages = load_file(transcripts.path("test"))
        segs = segment_seqs(archive)
        record = active_window(agent.messages)

        print(f"turn {turn}: context {len(context)} msgs ~{report.tokens} tok "
              f"| record {len(record)} | file {len(file_messages)} "
              f"(seal {conversation.seal}) | segments {segs} "
              f"| summary_calls {provider.summary_calls}")
        for event in turns:
            print(f"   turn_end ok={event.get('ok')} "
                  f"reason={event.get('stop_reason')} "
                  f"messages={event.get('messages')} "
                  f"error={event.get('error')}")
        for event in compacts:
            print(f"   COMPACT seq={event.get('seq')} "
                  f"{event.get('before')}->{event.get('after')} msgs "
                  f"{event.get('tokens_before')}->{event.get('tokens_after')} tok "
                  f"segment={event.get('segment')} "
                  f"notice={event.get('notice')!r}")
        for event in errors:
            print(f"   ERROR {event.get('message')}")

        # The record must hold every turn the server accepted, plus the
        # assistant messages. Nothing may leave it at compaction.
        missing = [
            number for number in range(1, turn + 1)
            if not any(str(message.get("content") or "")
                       .startswith(f"turn {number}:") for message in file_messages)
        ]
        if missing:
            print(f"   LOST from the record: turns {missing}")
        if len(file_messages) != len(record):
            print(f"   FILE MISMATCH: record {len(record)} vs file {len(file_messages)}")
        print()

    # Reload: what would the page / the next process see?
    reloaded_agent = Agent(provider=provider, toolbox=toolbox,
                           system_prompt="You are a test agent.", max_steps=40)
    reloaded = Conversation(reloaded_agent, "test", transcripts)
    rebuilt = Session(reloaded_agent, conversation=reloaded,
                      compactor=compactor, archive=archive)
    print(f"reload: record {len(active_window(reloaded_agent.messages))} msgs, "
          f"context {len(reloaded_agent.context_messages())} msgs, "
          f"file held {len(load_file(transcripts.path('test')))} "
          f"(seal {reloaded_agent.context_start - 1})")
    print(f"reload: transcript endpoint -> "
          f"{len(rebuilt.transcript()['messages'])} msgs, "
          f"complete={rebuilt.transcript()['complete']}")
    shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
