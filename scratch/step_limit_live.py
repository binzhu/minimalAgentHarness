"""Scratch rig: a real model turn that should run past the 12-step budget.

Run:  python3 scratch/step_limit_live.py

It builds the normal agent from config/, points it at a throwaway workspace and
transcript, asks for one command per step fifteen times, and prints what the
session kept. Nothing in the live server or memory/ is touched.
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.app import build_agent
from miniagent.conversation import Conversation, FileTranscriptStore
from miniagent.session import Session, STEP_LIMIT_NOTICE

PROMPT = (
    "Follow these rules exactly. You must run one Python snippet per step and "
    "wait for its result before the next step. Start at n=1 and call "
    "run_python with exactly this code: print('step-1'). Each reply you send "
    "must contain exactly one tool call, never two. When the result comes "
    "back, increase n by 1 and call run_python with print('step-N') the same "
    "way. Do not use a loop; each step is one plain print. Continue until you "
    "have run the snippet for n=15. Then answer: 'All 15 snippets ran.'"
)


def drain(sub) -> list[dict]:
    events, _ = sub.next_batch(0.2)
    while True:
        more, _ = sub.next_batch(0.05)
        if not more:
            return events
        events.extend(more)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="step-limit-live-"))
    (root / "workspace").mkdir(parents=True, exist_ok=True)
    built = build_agent(workspace=root / "workspace", max_steps=12,
                        stream=True)
    agent = built.agent
    transcripts = FileTranscriptStore(root / "transcripts")
    session = Session(agent,
                      conversation=Conversation(agent, "live", transcripts))
    print(f"model {built.model} at {built.base_url}; max_steps "
          f"{agent.max_steps}")

    failures: list[str] = []
    turn_events: list[dict] = []
    sub = session.subscribe(session.events.seq)
    if not session.start_turn(PROMPT)["ok"]:
        print("turn was refused")
        return 1
    session.wait_idle(900)
    turn_events = drain(sub)
    session.unsubscribe(sub)

    steps_seen = [e.get("step") for e in turn_events
                  if e.get("event") == "assistant"]
    tool_results = [e for e in turn_events if e.get("event") == "tool_result"]
    stops = [e for e in turn_events if e.get("event") == "stop"]
    ends = [e for e in turn_events if e.get("event") == "turn_end"]
    print(f"assistant steps: {steps_seen}")
    print(f"tool results: {len(tool_results)}")
    for result in tool_results[:4]:
        print(f"  {result.get('name')}: "
              f"{str(result.get('result'))[:300]!r}")
    for stop in stops:
        print(f"stop: reason={stop.get('reason')} steps={stop.get('steps')}")
    for end in ends:
        print(f"turn_end: ok={end.get('ok')} reason={end.get('stop_reason')} "
              f"steps={end.get('steps')} messages={end.get('messages')} "
              f"error={end.get('error')}")

    notice = STEP_LIMIT_NOTICE.format(steps=agent.max_steps)
    messages = agent.messages
    print(f"record: {len(messages)} messages; last role="
          f"{messages[-1].get('role') if messages else None}")
    print(f"last content: {str(messages[-1].get('content'))[:200]!r}"
          if messages else "last content: none")
    partial = [m for m in messages if m.get("role") == "assistant"
               and m.get("content") and m.get("content") != notice]
    kept_tools = [m for m in messages if m.get("role") == "tool"]
    print(f"partial assistant messages: {len(partial)}; "
          f"tool results kept: {len(kept_tools)}")

    if not ends:
        failures.append("no turn_end event")
    else:
        end = ends[0]
        if end.get("stop_reason") != "max_steps":
            failures.append(f"expected max_steps, got {end.get('stop_reason')}")
        if end.get("steps") != agent.max_steps:
            failures.append(f"step count {end.get('steps')}")
    if messages[-1].get("content") != notice:
        failures.append("the explanation is not the last message")
    if not partial and not kept_tools:
        failures.append("the partial work is missing")
    if not any(m.get("role") == "user" for m in messages):
        failures.append("the user message was dropped")
    live_notice = [e for e in turn_events if e.get("event") == "assistant"
                   and e.get("content") == notice]
    if not live_notice:
        failures.append("the explanation was not sent to the page")

    # The next turn must still be accepted by the model server.
    sub = session.subscribe(session.events.seq)
    if not session.start_turn(
            "Reply with the single word: continued. Do not use a tool.")["ok"]:
        failures.append("the follow-up turn was refused")
    else:
        session.wait_idle(300)
        follow = drain(sub)
        follow_end = [e for e in follow if e.get("event") == "turn_end"]
        if not follow_end:
            failures.append("no turn_end for the follow-up")
        elif follow_end[0].get("stop_reason") == "provider_error":
            failures.append("the follow-up turn hit a provider error")
        else:
            print(f"follow-up: ok={follow_end[0].get('ok')} "
                  f"reason={follow_end[0].get('stop_reason')}")
    session.unsubscribe(sub)

    print(f"transcript endpoint: {len(session.transcript()['messages'])} msgs, "
          f"last={str(session.transcript()['messages'][-1].get('content'))[:80]!r}")
    shutil.rmtree(root, ignore_errors=True)
    if failures:
        for failure in failures:
            print("FAIL:", failure)
        return 1
    print("PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
