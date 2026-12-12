"""Scratch: an old (version 1) transcript file must not lose its head.

Builds a segment + summary, then a window-only transcript beside it, loads it
as the server would, and checks the record, the context and reset.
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
from miniagent.providers import AssistantMessage
from miniagent.session import Session
from miniagent.tools import Toolbox

WINDOW = 16384


class Provider:
    model = "test"

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        return AssistantMessage(content="answer")


def message(role, text, stamp):
    return {"role": role, "content": text, "time": stamp}


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="compact-migrate-"))
    archive = Archive(root / "memory" / "test", max_bytes=WINDOW * 6)
    # The head, as an older build sealed it (43-ish messages, but 4 is enough).
    head = [message("user", "head question", 100.0),
            message("assistant", "head answer", 101.0)]
    archive.write_segment(head, "SUMMARY OF THE HEAD")
    # The window, as a version-1 file held it: messages only, no seal.
    window = [message("user", "window question", 200.0),
              message("assistant", "window answer", 201.0)]
    transcripts = FileTranscriptStore(root / "transcripts")
    transcripts.path("test").parent.mkdir(parents=True, exist_ok=True)
    transcripts.path("test").write_text(json.dumps(
        {"version": 1, "chat_id": "test", "saved_at": 0, "messages": window}))

    agent = Agent(provider=Provider(), toolbox=Toolbox(root / "ws"),
                  system_prompt="test agent")
    conversation = Conversation(agent, "test", transcripts)
    compactor = Compactor(Provider(), WINDOW, archive=archive)
    session = Session(agent, conversation=conversation, compactor=compactor,
                      archive=archive)

    record = active_window(agent.messages)
    context = agent.context_messages()
    print(f"migrated: record {len(record)} (want 4) | seal {conversation.seal} "
          f"(want 2) | context {len(context)} (want 4: system+summary+2)")
    print(f"  summary on wire: {bool(agent.summary)} | "
          f"context_start {agent.context_start}")
    print(f"  transcript endpoint: {len(session.transcript()['messages'])} "
          f"(want 4)")

    # A turn must persist the whole record, not the window.
    result = session.start_turn("new question")
    session.wait_idle(30)
    payload = json.loads(transcripts.path("test").read_text())
    print(f"after a turn: file {len(payload['messages'])} (want 6), "
          f"seal {payload['seal']} (want 2), version {payload['version']}")
    print(f"  start ok={result.get('ok')}")

    # Reset clears the transcript, keeps the sealed segments.
    session.reset()
    print(f"after reset: file exists={transcripts.path('test').exists()} "
          f"(want False) | record {len(active_window(agent.messages))} (want 0) "
          f"| segments {len(archive._seqs())} (want 1)")
    shutil.rmtree(root, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
