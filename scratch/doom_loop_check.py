"""Scratch rig: the doom-loop ladder, straight through `Agent.run`.

Run:  python3 scratch/doom_loop_check.py

A fake provider keeps re-issuing one identical tool call. The ladder must
observe at the 2nd repeat (call still runs + `loop_warning`), block at the 3rd
(tool not invoked, error result handed back), and end the turn at the 6th with
`stop_reason="doom_loop"`. Also checks the counting rules: a different tool in
between does not reset a streak, and changing the arguments does.
"""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.harness import Agent
from miniagent.providers import AssistantMessage, ToolCall
from miniagent.tools import Tool, Toolbox


class Repeater:
    """Emits the same (name, arguments) tool call on every request."""

    model = "test"

    def __init__(self, name: str = "tick", arguments: str = "{}") -> None:
        self.name = name
        self.arguments = arguments
        self.requests = 0

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        self.requests += 1
        # One fresh call id per request: what must be recognised as a repeat is
        # the (name, arguments) pair, not the id.
        return AssistantMessage(
            content=f"attempt {self.requests}",
            tool_calls=[ToolCall(f"call_{self.requests}", self.name,
                                 self.arguments)],
        )


class Mixed:
    """A script of calls, one per request."""

    model = "test"

    def __init__(self, script: list[tuple[str, str]]) -> None:
        self.script = script
        self.requests = 0

    def complete(self, messages, tools, on_delta=None,
                 reasoning_effort=None, cancel=None):
        entry = self.script[min(self.requests, len(self.script) - 1)]
        self.requests += 1
        if entry is None:
            return AssistantMessage(content="finished")
        name, arguments = entry
        return AssistantMessage(
            content=f"attempt {self.requests}",
            tool_calls=[ToolCall(f"call_{self.requests}", name, arguments)],
        )


class CountingToolbox:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def schemas(self):
        return []

    @property
    def names(self):
        return ["tick", "other"]

    def call(self, name: str, arguments: str) -> str:
        self.calls.append((name, arguments))
        return f"ran {name} {arguments}"


def run(agent: Agent) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    agent.on_event = lambda event, payload: events.append((event, payload))
    result = agent.run("do the job")
    return events, result


def check(failures: list[str], condition: bool, message: str) -> None:
    print(("  ok   " if condition else "  FAIL ") + message)
    if not condition:
        failures.append(message)


def main() -> int:
    failures: list[str] = []

    # -- the plain ladder: one repeated call, nothing else ------------------ #
    print("ladder: the same call every step")
    provider = Repeater()
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    # The turn's partial work is kept: the user message, the model's replies
    # and every tool result are still in the record when the loop stopped it.
    roles = [m.get("role") for m in agent.messages]
    check(failures, roles[:2] == ["system", "user"] and roles[-1] == "tool",
          f"partial work kept in the transcript, roles end with tool: {roles[-3:]}")

    warnings = [e for e in events if e[0] == "loop_warning"]
    check(failures, [w[1]["count"] for w in warnings] == [2, 3, 4, 5, 6],
          f"loop_warning counts are 2..6, got {[w[1]['count'] for w in warnings]}")
    check(failures, [w[1]["action"] for w in warnings]
          == ["observe", "block", "block", "block", "stop"],
          "ladder actions are observe, block x3, stop")
    check(failures, len([e for e in events if e[0] == "tool_skipped"]) == 5,
          "tool_skipped is emitted for every ladder trip")
    check(failures, toolbox.calls == [("tick", "{}")] * 2,
          f"tool ran on attempts 1 and 2 only, got {len(toolbox.calls)} runs")
    check(failures, result.stop_reason == "doom_loop",
          f"stop_reason is doom_loop, got {result.stop_reason}")
    stops = [e for e in events if e[0] == "stop"]
    check(failures, len(stops) == 1 and stops[0][1]["reason"] == "doom_loop",
          "stop event carries reason=doom_loop")
    tool_results = [m for m in agent.messages if m.get("role") == "tool"]
    blocked = [m for m in tool_results
               if str(m.get("content", "")).startswith("ERROR: you have called tick")]
    check(failures, len(blocked) == 3,
          f"three blocked calls got the explanatory error, got {len(blocked)}")
    check(failures, all("harness is blocking the repeat" in m["content"]
                        for m in blocked),
          "the blocked-call error explains why and how to recover")

    # -- a different call in between does not reset the streak -------------- #
    print("counting: a different tool in between does not reset")
    provider = Mixed([("tick", "{}"), ("tick", "{}"), ("other", "{}"),
                      ("tick", "{}"), ("tick", "{}"), ("other", "{}"),
                      ("tick", "{}"), ("tick", "{}")])
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    ticks = [c for c in toolbox.calls if c[0] == "tick"]
    check(failures, len(ticks) == 2,
          f"tick ran twice despite other calls in between, got {len(ticks)}")
    check(failures, result.stop_reason == "doom_loop",
          f"turn ended in doom_loop despite the interruptions, got {result.stop_reason}")
    stop_at = [w for w in events if w[0] == "loop_warning"
               and w[1]["action"] == "stop"]
    check(failures, len(stop_at) == 1 and stop_at[0][1]["count"] == 6,
          "the streak reached the stop threshold across the interruptions")

    # -- changing the arguments resets that signature's streak -------------- #
    print("counting: changed arguments reset the streak")
    a1, a2 = json.dumps({"n": 1}), json.dumps({"n": 2})
    provider = Mixed([("tick", a1), ("tick", a1), ("tick", a2), ("tick", a2),
                      None])
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    check(failures, [w[1]["count"] for w in events if w[0] == "loop_warning"]
          == [2, 2],
          f"each signature only reached x2 (observe), got "
          f"{[w[1]['count'] for w in events if w[0] == 'loop_warning']}")
    check(failures, result.stop_reason == "final_answer",
          f"the new signature started its own streak, no block or stop; got "
          f"{result.stop_reason}")
    check(failures, len(toolbox.calls) == 4,
          f"every call ran on its first repeat, got {len(toolbox.calls)}")

    # -- TWEAK 1a: path spelling does not hide a streak -------------------- #
    print("normalization: ./src/app.py and src/app.py are the same call")
    provider = Mixed([("tick", json.dumps({"path": "src/app.py"})),
                      ("tick", json.dumps({"path": "./src/app.py"})),
                      ("tick", json.dumps({"path": "./src/app.py"})),
                      None])
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    warnings = [e for e in events if e[0] == "loop_warning"]
    check(failures, [w[1]["count"] for w in warnings] == [2, 3],
          f"the path spelling variants share one streak (observe, block), got "
          f"{[w[1]['count'] for w in warnings]}")
    ran = [c for c in toolbox.calls if c[0] == "tick"]
    check(failures, len(ran) == 2,
          f"only the first two spellings ran, got {len(ran)}")
    check(failures, [c[1] for c in ran]
          == [json.dumps({"path": "src/app.py"}),
              json.dumps({"path": "./src/app.py"})],
          f"the tool still receives the original argument strings: {ran}")
    check(failures, result.stop_reason == "final_answer",
          f"the turn still finished normally, got {result.stop_reason}")

    # -- TWEAK 1b: JSON key order does not hide a streak ------------------- #
    print("normalization: reordered JSON keys are the same call")
    provider = Mixed([("tick", '{"a": 1, "b": 2}'),
                      ("tick", '{"b": 2, "a": 1}'),
                      ("tick", '{"b": 2, "a": 1}'),
                      ("tick", '{"b": 2, "a": 1}'),
                      ("tick", '{"b": 2, "a": 1}'),
                      ("tick", '{"b": 2, "a": 1}'),
                      None])
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    check(failures, result.stop_reason == "doom_loop",
          f"the reordered keys tripped the ladder, got {result.stop_reason}")
    stop_at = [w for w in events if w[0] == "loop_warning"
               and w[1]["action"] == "stop"]
    check(failures, len(stop_at) == 1 and stop_at[0][1]["count"] == 6,
          "the streak reached the stop threshold across the reordering")

    # -- TWEAK 1c: non-JSON arguments never crash the signature ------------ #
    print("normalization: non-JSON arguments fall back to the raw string")
    provider = Repeater(name="tick", arguments="not json at all {")
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    check(failures, result.stop_reason == "doom_loop",
          f"the raw-string ladder still works for malformed JSON, got "
          f"{result.stop_reason}")
    check(failures, [c[1] for c in toolbox.calls] == ["not json at all {"] * 2,
          "the tool received the raw arguments untouched")

    # -- TWEAK 2: per-tool-name soft budget -------------------------------- #
    print("soft budget: 10 different calls to one tool, one note, no stop")
    args = [{"i": i} for i in range(12)]
    provider = Mixed([("tick", json.dumps(a)) for a in args] + [None])
    toolbox = CountingToolbox()
    agent = Agent(provider=provider, toolbox=toolbox,
                  system_prompt="You are a test agent.", max_steps=50)
    events, result = run(agent)
    notes = [m for m in agent.messages
             if m.get("role") == "user"
             and "SYSTEM NOTE" in str(m.get("content", ""))]
    check(failures, len(notes) == 1,
          f"exactly one soft-budget note was injected, got {len(notes)}")
    check(failures, bool(notes) and "10 calls to tick" in notes[0]["content"],
          "the note names the tool and the count of 10")
    note_at = agent.messages.index(notes[0])
    tenth = next(i for i, m in enumerate(agent.messages)
                 if m.get("role") == "tool" and "i\": 9" in str(m.get("content", "")))
    check(failures, note_at < tenth,
          "the note precedes the 10th tool result in the transcript")
    check(failures, result.stop_reason == "final_answer",
          f"the turn still ends normally, got {result.stop_reason}")
    check(failures, len(toolbox.calls) == 12,
          f"every call ran (soft budget never blocks), got {len(toolbox.calls)}")
    wire_notes = [m for m in agent._wire_messages()
                  if m.get("role") == "user"
                  and "SYSTEM NOTE" in str(m.get("content", ""))]
    check(failures, len(wire_notes) == 1,
          "the note reaches the model on the wire exactly once")

    print()
    if failures:
        print(f"FAIL: {len(failures)} check(s) failed")
        return 1
    print("PASS: the doom-loop ladder behaves as planned")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())