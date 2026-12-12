# Status Update — a new message vanished, and compaction dropped the system prompt

**Date:** 2026-12-12 13:57
**Repo:** `~/diyAgentHarness` (branch `main`)
**Status:** implemented and committed (`002772e`). Two small fixes. A turn that runs out of
steps no longer deletes the user's message, and the first compaction no longer
summarises and archives the system prompt.

---

## 1. The report

From the person using it: "something about compaction or something is broken,
new message keep going away now."

The suspicion was compaction. Compaction turned out to be fine at keeping the
transcript; one real bug was next to it. The message loss came from the step
limit.

## 2. Bug 1 — a turn that hit the step budget was deleted whole

`Session._turn()` decided what to keep like this:

```python
ok = result.stop_reason == "final_answer"
kept = ok or stop_reason == "cancelled"
```

So a turn that ended with `max_steps` was treated like a failed turn:

```python
del self.agent.messages[max(turn_start, 0):]
```

The whole turn went, including the user's own question. The page then re-read
the transcript on `turn_end ok=false`, and the message was gone from the chat.
The step budget is 12 model calls (`--max-steps 12`), which a tool-heavy turn
reaches easily — so this looked like "my message keeps going away".

The harness already calls `max_steps` "a normal outcome, not an exception", and
the web page already draws `stopped after N steps` for it. The server was the
part that disagreed.

**Fix** (`miniagent/session.py`):

```python
kept = ok or stop_reason in {"cancelled", "max_steps"}
```

A turn that ended on tool results is a valid transcript: the tool result
belongs to the assistant's call, and the next user message follows it. Only a
turn that ended with an error is still removed.

## 3. Bug 2 — the first compaction swallowed the system message

`Compactor.compact()` takes `start` from the caller. `Session` passes
`agent.context_start`, which is **0** until the first compaction. So the first
compaction dropped `messages[0]` — the system prompt — into the stretch it
summarised and archived. The module's own docstring promises the opposite: "The
system message survives."

Seen in a repro: `memory/default/archive/0009.jsonl` held one message, and it
was the system prompt.

**Fix** (`miniagent/compaction.py`): the start index now has a floor at the
system message, for a caller that passes 0 as well as for one that passes
nothing.

```python
floor = 1 if messages and messages[0].get("role") == "system" else 0
if start is None:
    start = floor
start = max(floor, min(start, len(messages)))
```

This also makes the logged `before` count right: it was counting the system
message as a dropped message.

## 4. Changes

| File | Change |
| --- | --- |
| `miniagent/session.py` | `kept` also accepts `max_steps`; the comment says why. |
| `miniagent/compaction.py` | The cut never starts before the system message. |

## 5. Verification

- Tool-loop repro (a model that calls a tool forever, `max_steps=3`):
  - before — record `[]`, transcript `[]`;
  - after — record keeps the user message, the tool results and the stop.
- Small-window repro (window 300 tokens, six turns): no compaction starts at
  0 any more; the first compaction cuts at the first real turn boundary; the
  transcript keeps all six questions; a reload restores the same record and
  context.
- `scratch/compact_repro.py 0 20000`: turn 6 compacts
  `13 msgs / 15,078 tok → 10 msgs / 10,165 tok`, record 12, file 12 with
  `seal 4`, reload 12 / context 10, transcript 12 with `complete: true`.
- `compileall` over the two edited files.

Not checked: the live app against the model. I did not see the fix on the
screen.

## 6. Note about `scratch/server_repro.py`

It starts the server with a temporary runtime, but the archive path is built
from `PROJECT_ROOT / "memory" / <chat>` — the tracked folder, not the runtime
one. A run therefore adds fake segments to the real `memory/default/`. It
added segments 9 and 10 while testing here; both were removed, with their
summary files and index lines.

## 7. Open

- `stop_reason == "max_steps"` still sends `turn_end ok=false`, so the page
  re-reads the transcript. That is correct now (the turn is there) but no
  message says why the answer stopped after a reload; the note is drawn live
  only.
- A provider-error turn still removes the user's question. That is by design —
  nothing was answered and the page shows the error — but it is the remaining
  path where a sent message leaves the record.
