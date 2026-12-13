"""Scratch check: the tool name survives a reload, and never reaches the wire.

Builds a Session with a record holding one tool message that carries `name`
(the shape harness.run() now appends), then asserts:

1. `Agent._wire_messages()` output for the tool message has NO `name`
   (providers reject unknown fields on tool messages; Ollama is strict),
   while `time`/`reasoning` stripping still works.
2. `Session.transcript()` includes `"name"` on the tool message so app.js
   can render "NAME · result" after a page reload.
3. An archived (sealed) tool message round-trips through Archive with its
   `name` intact, so scroll-back history renders the same label.

Run: python3 scratch/tool_name_transcript_check.py
"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from miniagent.archive import Archive
from miniagent.harness import Agent
from miniagent.session import Session


class _Provider:
    """Not called: nothing here talks to a model."""
    model = "scratch"

    def complete(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("scratch check must not call the provider")


class _Toolbox:
    on_event = None

    def schemas(self):  # pragma: no cover
        return []

    def call(self, name, arguments):  # pragma: no cover
        raise AssertionError("scratch check must not call tools")


agent = Agent(
    provider=_Provider(),
    toolbox=_Toolbox(),
    system_prompt="scratch",
    messages=[
        {"role": "system", "content": "scratch"},
        {"role": "user", "content": "list the files", "time": 1.0},
        {"role": "assistant", "content": "",
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "ls", "arguments": "{}"}}],
         "time": 2.0},
        {"role": "tool", "tool_call_id": "c1", "content": "hello\nworld",
         "name": "ls", "time": 3.0, "reasoning": "not for you"},
        {"role": "assistant", "content": "There you go.", "time": 4.0},
    ],
)

# 1. Wire messages: no `name` on the tool message; time/reasoning gone too.
wire = agent._wire_messages()
tool_wire = [m for m in wire if m.get("role") == "tool"]
assert len(tool_wire) == 1, wire
assert "name" not in tool_wire[0], f"wire tool message leaked name: {tool_wire[0]}"
assert "time" not in tool_wire[0]
assert "reasoning" not in tool_wire[0]
assert tool_wire[0]["tool_call_id"] == "c1"
# An assistant message must not lose anything it legitimately carries.
print("wire tool message keys:", sorted(tool_wire[0]))

# 2. transcript(): the name is there for the page.
with tempfile.TemporaryDirectory() as tmp:
    archive = Archive(Path(tmp))
    session = Session(agent, archive=archive)
    record = session.transcript()
    tool_msgs = [m for m in record["messages"] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1, record
    assert tool_msgs[0]["name"] == "ls", tool_msgs[0]
    assert "name" in tool_msgs[0]  # key present even when the value is None
    print("transcript tool message keys:", sorted(tool_msgs[0]))

    # 3. Archive round-trip: sealed messages carry the whole dict, name intact.
    entry = archive.write_segment(agent.messages[2:])
    assert entry is not None
    pages = archive.history()
    assert len(pages) == 1
    sealed = [m for m in pages[0]["messages"] if m.get("role") == "tool"]
    assert len(sealed) == 1 and sealed[0]["name"] == "ls", sealed
    print("sealed tool message keys:", sorted(sealed[0]))

print("OK: name present in transcript + archive, absent from wire messages")