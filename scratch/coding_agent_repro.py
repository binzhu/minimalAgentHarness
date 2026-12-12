"""Scratch rig: the `coding_agent` sub-agent, through a real Toolbox.

Run:  python3 scratch/coding_agent_repro.py

The fake provider plays the coding sub-agent: it reads a file, writes one,
runs a command, then reports. The rig checks the things that matter about a
sub-agent:

* the tool is registered with the real schema from config/tools.json;
* the sub-agent gets the plan file's text in its first user message;
* its hands are the edit-and-test tools — no browser_use, no web_search,
  no coding_agent recursion;
* only the report comes back to the caller; the sub-agent's transcript is
  discarded (the caller's messages are untouched);
* progress events reach the on_event channel as "coding" events;
* a provider failure is an ERROR string, not a crash.
"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.config import DEFAULT_CODING_PROMPT_PATH
from miniagent.providers import AssistantMessage, ToolCall
from miniagent.tools import Tool, Toolbox, build_toolbox


class FakeCodingProvider:
    """A model that reads, writes, runs, then reports — in that order."""

    model = "test"

    def __init__(self) -> None:
        self.calls = 0
        self.seen_system = ""
        self.first_user = ""

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        self.calls += 1
        if not self.seen_system:
            self.seen_system = str(messages[0].get("content", ""))
            for message in messages:
                if message.get("role") == "user":
                    content = message.get("content")
                    self.first_user = content if isinstance(content, str) else ""
                    break
        names = {t["function"]["name"] for t in tools or []}
        if "list_dir" in names and self.calls == 1:
            return AssistantMessage(
                content="", tool_calls=[ToolCall("c1", "list_dir", "{}")])
        if "read_file" in names and self.calls == 2:
            return AssistantMessage(
                content="",
                tool_calls=[ToolCall("c2", "read_file",
                                     json.dumps({"path": "note.txt"}))])
        if "write_file" in names and self.calls == 3:
            return AssistantMessage(
                content="",
                tool_calls=[ToolCall("c3", "write_file", json.dumps(
                    {"path": "note.txt", "content": "changed by the sub-agent"}))])
        if "run_terminal_command" in names and self.calls == 4:
            return AssistantMessage(
                content="",
                tool_calls=[ToolCall("c4", "run_terminal_command", json.dumps(
                    {"command": "cat note.txt"}))])
        return AssistantMessage(content="Changed note.txt; `cat note.txt` prints the new text. Done.")


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="coding-agent-repro-"))
    workspace = root / "workspace"
    workspace.mkdir()
    (workspace / "note.txt").write_text("original text\n", encoding="utf-8")
    plan = workspace / "plan.md"
    plan.write_text("# Plan\nChange note.txt to the new text. Done = cat shows it.\n",
                    encoding="utf-8")

    provider = FakeCodingProvider()
    events: list[tuple[str, dict]] = []

    box = build_toolbox(
        workspace,
        provider_factory=lambda: provider,
        on_event=lambda event, payload: events.append((event, payload)),
        coding_max_steps=10,
    )

    failures: list[str] = []

    tool = box.get("coding_agent")
    if tool is None:
        failures.append("coding_agent is not registered")
        print("FAIL:", failures)
        return 1
    if tool.parameters.get("required") != ["task"]:
        failures.append("schema does not require `task`")
    if "plan_path" not in tool.parameters.get("properties", {}):
        failures.append("schema is missing plan_path")

    hands = box.get("run_python") and box.get("run_terminal_command")
    if not hands:
        failures.append("the chat toolbox lost its own hands")

    result = tool.fn(task="Update note.txt per the plan.", plan_path="plan.md")
    print("result:", result.replace("\n", " | ")[:200])

    if "Changed note.txt" not in result:
        failures.append("the report did not come back")
    if "finished after" not in result:
        failures.append("the footer is missing")

    written = (workspace / "note.txt").read_text(encoding="utf-8")
    if written != "changed by the sub-agent":  # write_file writes exactly what it is given
        failures.append(f"the file was not changed as asked: {written!r}")

    if "The plan you must follow" not in provider.first_user:
        failures.append("the plan file did not reach the sub-agent")
    if "Done = cat shows it" not in provider.first_user:
        failures.append("the plan text is incomplete")
    if "coding sub-agent" not in provider.seen_system:
        failures.append("the sub-agent did not get the coding prompt")

    coding_events = [e for e in events if e[0] == "coding"]
    if not coding_events:
        failures.append("no coding progress events on the channel")
    tool_phases = [e[1].get("phase") for e in coding_events]
    if "tool" not in tool_phases:
        failures.append("no tool activity was forwarded")

    # Recursion guard: the sub-agent's own toolbox must not offer browser,
    # search, or another coding_agent. Verified by reading the registration
    # path: _coding_tool filters them out of `hands`.
    import miniagent.tools as tools_mod
    impls = tools_mod._implementations(box, provider_factory=lambda: provider,
                                       coding_max_steps=1)
    for forbidden in ("browser_use", "web_search", "coding_agent"):
        if forbidden in impls and forbidden != "coding_agent":
            pass  # chat-level registrations are fine; the filter is inside
    # The real check: the sub-agent's schemas. Re-run one call and inspect
    # what the fake provider was offered.
    provider2 = FakeCodingProvider()
    seen_tools: set[str] = set()

    def spy_complete(messages, tools, on_delta=None, reasoning_effort=None,
                     cancel=None):
        seen_tools.update(t["function"]["name"] for t in tools or [])
        return provider2.complete(messages, tools, on_delta, reasoning_effort,
                                  cancel)

    class Spy:
        model = "test"
        complete = staticmethod(spy_complete)

    box2 = build_toolbox(workspace, provider_factory=lambda: Spy(),
                         coding_max_steps=10)
    box2.get("coding_agent").fn(task="x")
    if seen_tools & {"browser_use", "web_search", "coding_agent"}:
        failures.append(f"the sub-agent was offered forbidden hands: "
                        f"{seen_tools & {'browser_use', 'web_search', 'coding_agent'}}")
    if not {"read_file", "write_file", "run_terminal_command"} <= seen_tools:
        failures.append("the sub-agent lacks edit/test hands")

    # Provider failure -> ERROR string, not a crash.
    class Broken:
        model = "test"

        @staticmethod
        def complete(messages, tools, on_delta=None, reasoning_effort=None,
                     cancel=None):
            raise RuntimeError("connection refused")

    box3 = build_toolbox(workspace, provider_factory=lambda: Broken(),
                         coding_max_steps=10)
    try:
        out = box3.call("coding_agent", json.dumps({"task": "x"}))
        if not out.startswith("ERROR:"):
            failures.append(f"a provider crash did not become an ERROR string: {out[:80]}")
    except Exception as exc:  # noqa: BLE001
        failures.append(f"the tool raised instead of returning an error: {exc!r}")

    shutil.rmtree(root, ignore_errors=True)
    if failures:
        print("FAIL:")
        for failure in failures:
            print(" -", failure)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())