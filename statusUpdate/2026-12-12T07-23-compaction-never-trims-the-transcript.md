# Status Update — compaction never trims the transcript

**Date:** 2026-12-12 07:23
**Repo:** `~/diyAgentHarness` (branch `main`)
**Status:** implemented and committed (`77745e1`, with follow-up fixes in `2f74ebe` and `002772e`). Compaction now moves the model's window
and sets a summary. The transcript file keeps every message. A tool-heavy turn
compacts instead of being skipped forever, and the compaction line appears in
the chat and in `server.log`.
Supersedes the storage and update rules of
`2026-12-11T20-05-transcript-context-split-design.md` (the split it kept —
"context is derived, the record is the source of truth" — is the rule this
restores).

---

## 1. The report

Two things, from the person using it:

1. "It keeps trimming the latest message." Messages left the chat at compaction.
2. "It never showed the compaction message."

Both are real, and the log had the proof:

```
resumed bin: 431 messages from .../bin.json
context: bin maxContext 16,384: compacting at 13,107 of 16,384 tokens (exact: qwen4)
resumed bin: 2 messages from .../bin.json
```

A restart went from 431 messages to 2, and `memory/bin/archive/` still held one
old segment. So ~429 messages had left the file and were not in a new segment.

## 2. Two bugs, both reproduced

### 2.1 A tool-heavy turn disabled compaction forever

`Compactor._tail_start()` started at `len(body) - 8` and searched **forward**
for a `user` message. A turn with more than 8 messages (10 tool steps is 21)
has no `user` message at or after that index, so the search ran to the end,
`cut == len(body)`, and the method returned `None`. `compact()` then returned
`None` **silently**: no summary, no segment, no event, no log line.

Reproduced with the new rig (`scratch/compact_repro.py 10 4000`, window
16,384): the context grew to 63,828 tokens (390% of the window) over six turns
with `summary_calls 0` and no segments. That is the state the old version
reached: over the window, never compacting, and with no notice — because there
was no event to notice.

Fix: search **backward** from `len - keep_tail` to the nearest `user` message.
A turn boundary always exists (the first message of the window is a `user`
message), so a tool-heavy turn now compacts and keeps the whole turn rather
than splitting it. A skip is now printed:
`compaction skipped: only the kept tail is in the window (~N tokens)`.

### 2.2 Compaction rotated the transcript file

The split shipped on 12-11 made the transcript file hold "the messages since
the last seal", and compaction rotated it down to the tail. The head was only
in `archive/NNNN.jsonl`. So the file shrank at every compaction, and any path
that trimmed without a segment write lost messages for good. That is the actual
"messages vanish" the user saw.

## 3. The new rule

**`agent.messages` is the record and is never trimmed by compaction.** The
model reads a derived view:

```
system + latest summary + messages[context_start:]
```

- `Agent.context_start` — where the window begins. Compaction moves it forward.
- `Agent.summary` — the latest summary text, composed into a labelled message
  by the harness for the request only.
- The transcript file holds the whole record plus `seal` (`context_start - 1`,
  the record index). Version 2.
- Only two things remove a record message: a failed turn (rolled back whole)
  and an explicit `/reset`.

## 4. Changes

| File | Change |
| --- | --- |
| `miniagent/harness.py` | `SUMMARY_HEADER` (one definition; `compaction.py` re-exports it), `Agent.context_start` and `Agent.summary`, `context_messages()`; `_wire_messages()` and `context_report()` measure that view, with a new `summary` row. |
| `miniagent/compaction.py` | `compact()` no longer rewrites the list: it returns `cut` + `summary` and archives a copy of the messages that left the window. `_tail_start()` searches backward. |
| `miniagent/session.py` | Applies `result.cut`/`result.summary`; logs `compacted:` and `compaction skipped:`; `/transcript` returns the record (`complete: true`) instead of 5 segments + window; `_rebuild_context` restores the record and the seal, and migrates an old file from its segments. |
| `miniagent/conversation.py` | Version-2 file: whole record + `seal`; `load_state()`; `save()` no longer slices; reset clears the summary and the window pointer. |
| `miniagent/archive.py` | New `messages()` (oldest first) for the one-time migration. |
| `miniagent/server.py` | Resume line shows both numbers: `resumed bin: 431 messages (context 24)`. |
| `miniagent/web/app.js` | Hides the scroll-back sentinel when the transcript is complete; `/context` and `/status` use the window's message count. |
| `README.md` | The new rule, the corrected reset behaviour, the backward cut, the never-interrupt-a-turn note. |

## 5. Verification

Rigs in `scratch/` (no dependencies, no test framework in this repo):

- `compact_repro.py 0 20000` — window 16,384. Turn 6 compacts
  `14 msgs / 15,078 tok → 10 msgs / 10,165 tok`; the record keeps 12 messages,
  the file holds 12 with `seal 4`; reload restores 12/context 10; `/transcript`
  returns 12 with `complete=true`. The notice is in the `compact` event.
- `compact_repro.py 10 4000` — 10 tool steps per turn, the bug case. Compaction
  runs every turn (`45 msgs / 21,408 → 24 msgs / 10,779`), the context stays at
  ~10.8k instead of growing to 63,828, and the record reaches 132 messages with
  nothing lost.
- `compact_migrate.py` — a version-1 file with one sealed segment: record 4,
  seal 2, context `system + summary + 2`; one turn writes 6 messages with
  `seal 2`; `/reset` removes the file, keeps the segment.
- `server_repro.py` — the real HTTP server (`--context-tokens 1500`) against a
  stub model: transcripts 2 → 4 → 6 → 8 → 10, never shrinking; `compacted:` and
  `compaction skipped:` lines in `server.log`; after a restart the transcript
  is unchanged and the resume line shows `10 messages (context 10)`.
- `node --check miniagent/web/app.js`; `compileall` over the package.

## 6. Limits

- The window can still be too small for the floor (system + summary + one
  turn). Compaction then runs every turn and the chat note says so. The budget
  must be smaller than what the model server serves, and a turn is never
  interrupted to make room — the user asked for that.
- `/history` and the page's scroll-back code still exist but are no longer
  reached: the record is complete. The endpoint is harmless and useful for
  reading an archive by hand.
- The transcript file grows without limit. That is the requested trade — the
  record is not shortened — and one message costs its text plus its attachment
  ids (kilobytes), not the bytes.
- An old file is migrated on first load from its segments. A file whose head
  was lost *before* this fix (like `bin.json`, which went 431 → 2 with no
  segment) cannot be recovered; the archive only ever held what it held.
