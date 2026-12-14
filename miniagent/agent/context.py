"""Live context: state the model needs this request, appended at the end.

Two kinds of text never belong in the stored transcript:

* the date, which changes by itself;
* a reminder of the agent's step budget, which only applies to the run.

Storing them in `messages` makes the transcript assert something stale, and it
also rewrites the system message when the value changes, which throws away the
model server's cached prefix. So the harness builds one small message from the
functions here and appends it to the request after the conversation, in
`_wire_messages()`, without writing it to `messages`. The cache up to the last
real message stays valid, and the next request starts from the same history.

Order is fixed — date first, then the budget — so repeated requests share the
longest possible prefix. Nothing here reads tool output or user text: every
line is derived from the harness's own state.
"""

from __future__ import annotations

HEADER = "[live context — generated for this request, not part of the conversation]"
STEPS_TEMPLATE = (
    "Be mindful of your resources: you have at most {max_steps} "
    "tool-call steps for {scope}."
)


def steps_line(max_steps: int, scope: str = "this turn") -> str:
    """The budget reminder, for an agent whose profile sets a limit."""
    return STEPS_TEMPLATE.format(max_steps=max_steps, scope=scope)


def compose(*, date: str | None = None, max_steps: int | None = None,
            scope: str = "this turn") -> str | None:
    """The trailing message for one request, or None when it has nothing.

    Callers pass `clock.today_line()` and the agent's resolved budget. A
    profile without `max_steps` still gets the date; that is why this returns
    a string rather than taking both values as required.
    """
    lines: list[str] = []
    if date and date.strip():
        lines.append(date.strip())
    if max_steps is not None:
        lines.append(steps_line(max_steps, scope))
    if not lines:
        return None
    return HEADER + "\n" + "\n".join(lines)
