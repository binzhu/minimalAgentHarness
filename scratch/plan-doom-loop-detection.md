# Plan: doom-loop detection for the agent harness

Agreed with the user 2026-12-13. Modeled on OpenRouter Agent SDK's documented
doom-loop detection (https://openrouter.ai/docs/agent-sdk/call-model/doom-loop-detection
and their Nov 2026 tutorial), which they tested across six models: detection cut
tool calls from 314 to 64 and spend from $0.29 to $0.05 across 18 runs.

## Why

The agent repeatedly fell into loops this session: the same verification/tool
call re-issued over and over with identical arguments, each returning the same
result, burning the step budget on the loop itself. Prompt rules alone did not
stop it. The fix must be structural: the harness refuses the repeat.

## Current seed code

miniagent/harness.py, in the agent loop (~line 505-520):

    signature = (call.name, call.arguments)
    if signature == last_signature and signature in seen:
        result = (f"ERROR: you just called {call.name} with these exact arguments, "
                  f"and already got this result:\n{seen[signature]}\n"
                  "Do not repeat it. Use the result above and continue.")
        self._emit("tool_skipped", step=step, name=call.name)
    else:
        result = self.toolbox.call(call.name, call.arguments)
        seen[signature] = result
        last_signature = signature

This only catches an IMMEDIATE repeat (same signature as the very last call).
The ladder below generalizes it to streaks.

## Design: the ladder

Per-turn state: `streaks: dict[signature, int]` counting how many times in a
row the model has issued the same (name, arguments) call AFTER seeing the
previous result. Counting rule (OpenRouter's): the streak grows only when the
model saw the result and retried; several identical calls within one reply
count as one; using a different tool in between does NOT reset a streak;
changing the arguments DOES reset that signature's streak.

Thresholds (OpenRouter's tested defaults):

- **observe @ 2** — on the 2nd identical call: emit a `loop_warning` event
  (payload: name, count) and DRAW IT IN THE CHAT (miniagent/web/app.js: add
  `loop_warning` to the EVENTS list and a handler that appends a note line,
  e.g. "repeated identical call: NAME (x2) — stop if it happens again").
  The call still executes.
- **block @ 3** — on the 3rd identical call: DO NOT execute it. Return an
  error result to the model explaining why, e.g.:
  "ERROR: you have called NAME with these exact arguments 3 times in a row
  and each time got the same result. The harness is blocking the repeat.
  Do something different: use the results you already have, or take a
  different action. If the task is done, answer the user."
  Emit `tool_skipped` (existing event) plus `loop_warning` with count=3 so
  the chat shows the block. The turn continues — the model gets a chance to
  recover in-band. This is the step that actually prevents the loop.
- **stop @ 6** — on the 6th identical call: end the turn. Reuse the existing
  stop machinery: emit `stop` with reason `doom_loop` (the page already
  handles stop reasons; check app.js `stop(ev)` handler and add a notice for
  `doom_loop` similar to the max_steps notice), then return an AgentResult
  with stop_reason="doom_loop". The turn's partial work is kept (same as
  max_steps: the session keeps step-limited turns — check session.py's
  `kept` set and add "doom_loop" so the partial work and a notice persist,
  mirroring the STEP_LIMIT_NOTICE pattern with a DOOM_LOOP_NOTICE).

Matching: EXACT repeats only — (call.name, call.arguments) string equality,
no normalization. (User confirmed: safest, fewest false positives. OpenRouter's
loopKey normalization is a future option, not in this change.)

Logging: every ladder trip (observe/block/stop) writes one line to the server
log via the existing `log()` helper: timestamp, chat id, tool name, count,
action taken.

## Scope of changes

1. miniagent/harness.py — streak tracking + ladder in the agent loop; replace
   the current immediate-repeat guard (the ladder subsumes it: the guard's
   behavior is the block@3 step, and observe@2 fires earlier). Keep
   `tool_skipped` emission for compatibility.
2. miniagent/session.py — add "doom_loop" to the kept stop reasons so a
   stopped turn's partial work persists; add DOOM_LOOP_NOTICE assistant
   message (mirror STEP_LIMIT_NOTICE) emitted as an assistant event.
3. miniagent/web/app.js — EVENTS list += "loop_warning"; handler appends a
   note; stop handler shows a doom_loop notice line.
4. Scratch test: scratch/doom_loop_check.py — fake provider that returns the
   same tool call repeatedly; assert: call 1 executes, call 2 executes +
   loop_warning, call 3 blocked (tool not invoked, error result returned),
   calls 4-5 blocked, call 6 ends the turn with stop_reason="doom_loop" and
   the notice is in the transcript. Also assert a DIFFERENT call in between
   does not reset the streak (per the counting rule), and changing arguments
   does reset it.

## Verification

- python3 -m py_compile on changed files
- node --check miniagent/web/app.js
- python3 scratch/doom_loop_check.py passes
- Existing scratch scripts still pass: tool_name_transcript_check.py,
  failed_turn_check.py, tool_call_render_check.py, coding_agent_repro.py,
  step_limit_repro.py

## Constraints

- Do not commit (the main agent commits after review).
- Working tree: only statusUpdate/2026-12-13T08-55-browser-credential-prompt-design.md
  is untracked; everything else is committed at aa33f0d. Do not touch that
  design doc.
- Report: files changed, diff summary, verification output.
