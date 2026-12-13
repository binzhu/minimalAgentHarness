# Plan: append-only chat UI + failed turns kept in transcript

Agreed with the user 2026-12-12. Four changes; do not commit; report back.

## 1. app.js — append-only during a turn (flicker fix)

Current bug: during a long turn the chat UI strobes — the latest message
appears and disappears repeatedly. Cause: `resync()` does
`log.replaceChildren(...)` and redraws from `/transcript`, which during a
turn deliberately EXCLUDES the in-progress turn (session.py `transcript()`
uses `messages[:self._turn_msg_start]`). Every resync mid-turn wipes the
bubble, then stream replay adds it back. Resync is triggered by `gap`
events, SSE `onerror` (2s debounce), and failed `turn_end`.

New invariant (user's words): "when chat ui is actively working, there should
always only be appending. even at compaction, it should not touch what's on
screen, just add the compaction message, and stop. the only process that
would redraw should be reset."

Changes:
- `resync()` must NEVER replace the log while a turn is running (`busy`).
  - `gap` event while busy: do nothing visible (optionally a tiny status
    note is fine, but no redraw). The stream keeps running; seq dedupe makes
    replay safe.
  - SSE `onerror` while busy: reconnect the EventSource silently (open a new
    stream from `lastSeq`), no redraw. If reconnect fails, show a small
    appended "reconnecting…" state (the existing setState mechanism is fine)
    and keep retrying via the existing scheduleResync debounce — but the
    retry must not replaceChildren while busy.
- Failed `turn_end` (`!ev.ok`): REMOVE the resync call. The error note is
  already appended by the turn_end handler; keep that. No re-read.
- Full `replaceChildren` redraw remains ONLY in: initial page load path and
  the `reset()` handler. Verify compaction path stays append-only (it
  already is — the `compact` handler only queues a note).
- Keep the existing seq-dedupe logic in openStream; it is what makes silent
  reconnect safe.

## 2. session.py + harness.py — failed turns stay in the transcript, never fed to the model

Current: a hard-error turn (provider error / harness exception) is deleted
whole (`del self.agent.messages[turn_start:]`, session.py ~line 338) BEFORE
`_persist()`, so the failed turn leaves no trace in the transcript file.

New rule (user's words): "keep everything on the transcript, only fix context
as needed, like not feeding failed turn to model" and "everything stays in
transcript. we can choose to not show it later on the UI."

Changes:
- On a non-kept turn (hard error): do NOT delete messages. Instead append an
  assistant error note message (so the transcript records why the turn
  failed) and mark the failed turn's messages so context building skips them.
  Simplest robust approach: record `turn_start` and the failure; add a
  `failed_from` marker or set a flag on each message of the failed turn
  (e.g. `msg["failed"] = True`) — coding agent's choice, but the record must
  survive `_persist()`/reload and the context builder must exclude it.
- Context building: `_wire_messages` (harness.py ~line 320) and whatever
  computes the model's window must skip messages flagged failed, exactly as
  rollback did before. Verify compaction (compaction.py) and
  `context_report()` also skip them — a failed turn must never enter a
  summary or the token count.
- `transcript()` (session.py ~line 552): include the failed messages so a
  reload draws them (user: "we can choose to not show it later on the UI" —
  drawing them for now is fine; a future UI toggle may hide them).
- `turn_end` still emits `ok=false` with the error; app.js no longer resyncs
  (see #1), so nothing else changes.
- The step-limit (`max_steps`) and cancelled paths are UNCHANGED — they were
  already kept.

## 3. events.py — RING_SIZE 2000 -> 10000

One-line change, user approved. Memory cost is a few MB; it makes
gap-during-long-turn far rarer.

## 4. server.py — log gap emissions

In `_events` (~line 858), when a `gap` record is sent to a subscriber, write
one line to the server log (the existing `log()` helper / stderr with
timestamp) including the gap seq and the subscriber's `since`. Read-only
diagnostics; no behavior change.

## Verification (no pytest in repo; use scratch scripts)

- scratch/append_only_check.py: simulate the event stream handlers' logic or
  at minimum assert via code inspection + a small jsdom-free harness is not
  possible; instead:
  - Python side: build a Session-like flow with a fake provider that raises
    mid-turn; assert (a) transcript file/store contains the failed turn's
    messages after the turn, (b) `_wire_messages` output excludes them,
    (c) `context_report` token count excludes them, (d) a second turn's wire
    messages do not contain them.
  - JS side: `node --check miniagent/web/app.js`; grep-level assertions that
    `replaceChildren` appears only in the load/reset paths and that the
    `turn_end` handler no longer calls `resync` on failure.
- Run existing scratch regression scripts if any still pass (scratch/ has
  coding_agent_repro.py, tool_name_transcript_check.py).
- python3 -m py_compile on all changed python files.

## Constraints

- Do not commit. Working tree only.
- Do not touch the uncommitted tool-name changes already in the tree
  (harness.py, session.py, app.js, scratch/tool_name_transcript_check.py) —
  they are part of the same tree; build on top, do not revert.
- Report: files changed, diff summary, verification output.