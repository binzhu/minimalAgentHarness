# Transcript/context split — compaction trims context only; the record is sealed, never redrawn

Date: 2026-12-11 (Fri, evening)

> **Superseded 2026-12-12** by
> `2026-12-12T07-23-compaction-never-trims-the-transcript.md`. This note's
> "context is derived, the record is the source of truth" idea survives, but
> the storage rule it chose (the transcript file holds only the window since
> the last seal, and compaction rotates it) trimmed the transcript at every
> compaction and was replaced: `agent.messages` is now the whole record and
> compaction only moves `context_start`. Reset no longer leaves segments that
> a reload can resurrect — the record is the file.

Supersedes parts of `2026-12-11T05-34-compaction-archive-and-scrollback-design.md`:
specifically the invariant "reset archives first" and the UI behavior of
resyncing on compaction. The archive *write* path (`miniagent/archive.py`) is
kept as-is — this design reuses it.

**Decisions resolved while reviewing (2026-12-11):**

1. **Storage: rotate-at-seal.** At compaction the head of the active transcript
   moves into a numbered segment; the active file keeps only the messages since
   the seal. The full record is sealed segments + active file, with no message
   stored twice. (This resolves a contradiction in the first draft, which
   simultaneously claimed the active file was append-only-forever, that
   compaction never touches it, and that reload concatenates 5 segments + the
   active file — those three cannot all hold.)
2. **Summary: incremental, latest-only.** Each `summaries/NNNN.md` covers only
   the chunk sealed with it; the context carries the *latest* summary, not all
   of them. This is a deliberate change from today's behaviour (see
   [Summary](#summary-incremental-latest-only)). It is reversible; a
   self-describing marker is added so a future switch is cheap.
3. **Scroll-back cursor.** `/transcript` returns `oldest_segment` so the first
   scroll-back fetch asks only for segments *older* than the 5 already drawn —
   no duplication. (See *Scroll-back* for the one known gap this leaves.)

**Status: implemented 2026-12-11.** Built and verified end to end; see
*Implementation notes* for what shipped, how existing transcripts migrate, and
the one known UI gap.

## The problem this solves

Today compaction rewrites the transcript in place (`messages[:] = system +
[summary] + tail`) and the UI resyncs from it, so a compaction visibly erases
messages from the chat — and after a reload they are gone from view because
`/transcript` returns only the trimmed live window. That is the "messages
vanish and don't come back" problem. The transcript on disk is never actually
lost (the archive holds it), but the *reading experience* treats compaction as
deletion.

## The new model, in one sentence

**Compaction trims the context the model sees and seals the older transcript
into numbered segments; the full record — sealed segments plus the active file —
is never redrawn in the UI.**

## Two structures, split

Today `agent.messages` is both the transcript and the context. They become
separate:

* **Context** — what goes on the wire: `system + latest summary + tail`.
  Rebuilt at compaction. This is what `estimate_tokens` / `needed()` measure.
* **Transcript (the record)** — every user and assistant message, ever, in
  order, held as **sealed segments** (numbered files, written at compaction)
  plus the **active file** (messages since the last seal). This is what the UI
  renders and what `/transcript` reconstructs.

The harness's `self.messages` becomes the context. The record is a separate
store (the active file + sealed segments).

## Storage layout (unchanged from the archive design, with two amendments)

```
memory/<chat id>/
  archive/0001.jsonl      # sealed head, written at compaction (existing)
  summaries/0001.md       # summary as of compaction 1 (existing)
  index.jsonl             # one line per segment (existing)
transcripts/<chat id>.json  # the ACTIVE transcript: messages since the last seal
```

The active file is the current window of the record; `archive/` plus the active
file is the whole conversation, with no message stored twice — exactly the
property the existing `archive.py` already keeps ("`archive/` plus that file is
the whole conversation with no message stored twice").

**Amendment 1 — the summary is not a transcript message.** Today the summary
is injected into the transcript as a `user`-role message so the model sees it.
In the new model summaries live *only* in `summaries/NNNN.md`; the record never
contains one. When sealing the head at compaction, any summary message still
present in the old transcript is identified and dropped (it is synthetic — the
real summary is the file). Context rebuild reads the latest summary *file* and
prepends it.

**Amendment 2 — the active file rotates at seal; it is not append-only-forever.**
`transcripts/<chat id>.json` holds the messages since the last seal. It grows as
turns append, bounded by the 80% trigger. At compaction the head (everything but
the kept tail) is sealed into `archive/NNNN.jsonl` and the active file is
rotated down to the kept tail. Between seals it is append-only; at a seal it
rotates. The *record* (segments + active) is what is append-only in spirit —
nothing is ever rewritten or lost, only moved from the active file into a sealed
segment. The context is derived from the active file plus the latest summary
file, never stored separately.

## Compaction

Trigger unchanged: context estimate over the 80% threshold (256k × 0.8 ≈ 209k
tokens; that also bounds the active file's growth between seals).

At compaction:
1. Write the sealed segment + summary file + index line (existing archive path,
   turn boundary, write-before-drop invariant — all kept).
2. Rotate the active file down to the kept tail.
3. Rebuild context as `system + latest summary + tail`.
4. Emit a `compact` event with a display note.

What compaction does **not** do: touch the UI transcript, or trigger any redraw.
(It does rotate the active file on disk — that is the seal — but the on-screen
transcript is untouched.)

## Summary (incremental, latest-only)

Each `summaries/NNNN.md` summarises **only the chunk sealed with it** — it never
re-summarises the previous summary. The context carries the **latest** summary,
not all of them.

This is a **deliberate change from current behaviour.** Today `Compactor.compact()`
keeps *all* prior summaries on the wire (`kept`, `compaction.py:185,203`), so the
model still sees every earlier summary. Under the new model the rebuild reads the
latest summary file fresh and does **not** carry `kept` forward.

**Interim cost (accepted).** While latest-only is in effect the model's working
memory is capped at *one chunk* (the most recent compaction's summary) plus the
kept tail; everything older is off the wire until the policy is revisited. For a
long chat the early history goes invisible to the model. This is recoverable (see
below), but answers in the meantime may be worse or repeat questions.

**Reversibility.** The decision is cheap to reverse because the policy lives in
exactly two places — what the summariser is fed, and what the context rebuild
prepends — and the on-disk format is identical under either policy (one numbered
summary file per compaction, raw-message segments beside it). Nothing is ever
deleted, so any policy can be rebuilt from disk. To keep a future switch clean:

* **Record summary coverage on the `index.jsonl` line** — e.g.
  `"summary_mode": "incremental"` — so a reader or a future re-summariser can
  tell whether a file covers only its own chunk or everything before it. Without
  this, switching later is archaeology.
* The switch applies **going forward**; chats compacted under the old policy keep
  their chains and get a seam at the switch point.

## Turn rollback

A turn that ends without an answer is removed whole today
(`session.py:266-272`): a failed multi-step turn can end on tool results that
belong to a question no longer being asked, and the model would reject the
transcript. A **cancelled** turn is kept — whatever the model wrote stays.

Under the split the same rule applies to **both** structures:

* **Failed turn** — removed from the context *and* rolled back out of the active
  file. This is the one carve-out from "the record is append-only": a turn that
  produced no answer never becomes part of the record.
* **Cancelled turn** — kept in both the context and the active file.

Without this rule a failed turn sealed into the record would be re-derived into
the context on the next rebuild, resurrecting the exact state the rollback
exists to drop.

## UI behavior

* **Live session:** append-only. New messages append; a compaction appends a
  single non-transcript, non-context **note** at the current point:
  *"Our conversation was compacted — I still remember most of our recent
  messages."* (wording tentative). No resync, no redraw, no scroll jump.
* **The note is live-only.** It is a UI artifact, not a transcript message.
  After a reload it is gone; the reloaded transcript is clean, with no marker
  of where compaction happened. (Deliberate: simpler, and the reader who
  wants the history scrolls back.)

## Load / reload reconstruction

`/transcript` reconstructs rather than returning the live window:

* The **5 most recent sealed segments** (from `index.jsonl`, newest first,
  read backward) **plus the active transcript file** — 6 files total. Because
  the active file holds only messages since the last seal, concatenating the
  segments with it is duplication-free.
* Concatenated in order, minus any summary messages (amendment 1).
* Reconstruction must preserve the display-only `reasoning` and `tool_calls`
  fields (the page replays the thinking channel after a reload); the context
  derivation strips `reasoning` on the way to the wire, as `_wire_messages`
  already does.
* **Mid-turn:** while a turn is running, `/transcript` still stops short of the
  in-flight turn and hands back `since = _turn_seq` so the client replays the
  turn from events rather than drawing the user message twice. Reconstruction
  must keep that behaviour.
* The compaction note is not included (live-only).

## Scroll-back beyond the 6 files

The scroll-back scaffolding in `app.js` (`historyTop` sentinel, `HISTORY_PAGE`,
`history.pages`, `/history?before=<seq>`) and the `GET /history` endpoint
**already exist and are wired** (`server.py:757,827`; `Archive.history()` /
`has_before()` at `archive.py:125-144`). Scrolling up past the 6 loaded files
loads older segments on demand, newest-first, with the page cap (~10 pages) and
position-holding as designed in the 05-34 note. The 6-file load is the starting
view, not the boundary of what is reachable.

**One addition — the first-page cursor.** `/transcript` now returns
`oldest_segment`, the seq of the oldest segment it drew. The page keeps it as
`historyCursor` and uses it as the `before` cursor on the *first* scroll-back
fetch (once a page is loaded the cursor is that page's lowest seq, as before).
Without this the first fetch would re-request the newest segments — the same 5
`/transcript` already drew — and render them twice. The `/history` endpoint is
unchanged; only the client's initial cursor is seeded from the response.

### Known gap — a segment can briefly drop out of scroll-back

A rare, self-healing inconsistency. It needs **all** of: a chat with **more than
5 segments**, the reader having **scrolled back** (loaded older pages), a
**compaction during the session** that pushes `oldest_segment` forward, and then
a **resync** (failed turn, gap, or reconnect). On that resync the live part is
redrawn from the new 5-segment window while the already-loaded pages are *kept*
(kept deliberately, to avoid a scroll jump) — so the one segment that fell out
of the new window is in neither, and is briefly missing from the view.

Accepted, not fixed: the alternative (resetting the loaded pages on every resync)
causes the scroll jump the position-holding exists to prevent. **A reload fixes
it** — the fresh `/transcript` re-anchors `historyCursor` and scroll-back reaches
every segment again. No data is lost; the segment is intact on disk throughout.

## `/reset` — destructive by user choice (behavior change)

`/reset` now means: **clear the context and the active transcript. No
compaction, no archiving, no summary.** The user chooses to start over; the
data in the current chat is lost, deliberately.

**Deliberate consequence — sealed segments survive reset.** Reset does not
touch `archive/`, `summaries/`, or `index.jsonl`. Because reload reconstructs
from the 5 most recent sealed segments + active file, **a reload after reset
will partially resurrect the conversation** (everything within the last 5
segments; older history is reachable only by scrolling back). This is
accepted: the record's "nothing is ever deleted" invariant outranks reset.
Reset clears the *working* conversation, not the *record*. If full erasure is
ever wanted, it is an explicit, separate action (e.g. `--purge`), never the
default.

**Edge case — a chat that never compacted.** It has no sealed segments, so the
active file is the only copy of it. After reset there is nothing to reconstruct
from: "partially resurrect" degrades to **nothing resurrects**. This is the one
case where reset is total loss, and it is accepted for the same reason — the
user chose to start over. (The 05-34 note's "archive before reset" guard, which
prevented exactly this, is deliberately dropped here.)

This **reverts** the 05-34 design's "reset archives first" invariant and the
`Session.reset()` archive-before-clear code; that code comes out.

## Invariants (replaces the 05-34 list where they conflict)

1. **The record is append-only in spirit.** Sealed segments are never
   rewritten, and the active file rotates at seal time (head → segment) but is
   never trimmed mid-life. The only removals are a rolled-back **failed** turn
   (see Turn rollback) and an explicit, user-chosen `/reset` (active file only).
2. **Context is derived, never stored.** `system + latest summary file + tail`;
   rebuilt at compaction; measured for the 80% trigger.
3. **Sealing happens at compaction only**, at a turn boundary, write-before-drop
   (existing archive invariants 2 and 3 — kept verbatim).
4. **The summary is context-only.** It never appears in the record, the UI, or
   `/transcript`; it lives in `summaries/NNNN.md`, and each file covers only its
   own chunk (incremental, latest-only).
5. **Compaction never redraws the UI.** It emits one note; the transcript on
   screen is untouched.
6. **Reload reconstructs:** 5 sealed segments + active file; scroll-back goes
   beyond.
7. **Reset is destructive and local to the active transcript.** Sealed segments
   and summaries are untouched by everything short of manual deletion.

## Code anchors (what changes)

| Piece | Today | New |
|---|---|---|
| `Agent.messages` (harness) | transcript + context | context only |
| `Session._turn` / `_persist` | appends to messages, saves whole list | appends to active transcript file; context derived |
| `Compactor.compact()` | rewrites `messages[:]`, keeps all summaries (`kept`) | seals head, rotates active file, rebuilds context from latest summary file; transcript record otherwise untouched |
| `Session.transcript()` | returns live window | reconstructs 5 segments + active; returns `oldest_segment` |
| `Session.reset()` | archives first, then clears | clears context + active file only |
| `attachment_ids` | `Conversation` scans `agent.messages` | new `Session.attachment_ids()` = active window + `Archive.attachment_ids()` (segments); `server.py` retains on it — see below |
| `app.js` `compact` handler | `resync()` (redraw) | append note only |
| `app.js` scroll-back | wired | + `historyCursor` seeded from `/transcript`'s `oldest_segment` |
| `/history` endpoint | **built** (`server.py:757,827`) | unchanged |

**Upload retention.** `uploads.retain(...)` used to scan `agent.messages`, which
after the split is the context (tail) only — an attachment referenced solely by a
sealed record message would be garbage-collected at the next start and render
broken after a reload. The fix shipped: a new `Session.attachment_ids()` combines
the active window (`Conversation.attachment_ids()` scans `agent.messages`; system
and summary carry no attachments, so that is already the window) with
`Archive.attachment_ids()` (every id in every sealed segment). Retention now runs
*after* the Session is built — `Session.__init__` rebuilds the context first — so
it scans the ready record.

**`Session.say()` and turn rollback needed no code change.** Both fall out of the
active window being *derived* from `agent.messages`: `say()` appends to the
context and `_persist()` saves the derived window, so a scheduler reply lands in
the record by itself; a failed turn is deleted from `agent.messages`, so the
derived window never contained it. (The cron *operator* agent is a separate,
stateless agent and is untouched by the split — its reply reaches the chat via
`say()`.)

## Build order

1. Split context from transcript in `Session`/`Agent` (the core refactor).
2. Compaction: seal (existing) + rotate active file + rebuild context from the
   latest summary file (do **not** carry `kept`); drop summary from the sealed
   head; emit note; add `summary_mode` to the index line.
3. `/transcript` reconstruction (5 sealed + active, summary-free, preserving
   `reasoning`/`tool_calls`, keeping mid-turn `since` behaviour).
4. `app.js`: compaction appends note instead of resyncing; keep append-only
   live behavior.
5. Upload retention: point `attachment_ids()` at the record.
6. `/reset`: remove archive-first code; clear context + active file.
7. README + supersede the 05-34 note's reset/UI sections.

Steps 1–4 are the minimum coherent change; 5–6 are small and independent.
Scroll-back and `/history` already exist and need no build step.

## Implementation notes (shipped 2026-12-11)

All seven steps are done. The backend is verified end to end against the real
classes with a fake provider (30 checks in a scratch harness kept outside the
repo, since there is no test framework here): latest-only compaction, seal +
rotate + rebuild inside a live turn cycle, active-window persistence, startup
context rebuild, `/transcript` reconstruction + cursor, attachment retention
across segments, and reset leaving segments intact. The frontend is
syntax-checked and logic-reviewed; it has no browser harness.

* **Files touched:** `session.py` (rebuild context at init; reconstruct
  `transcript()` + `oldest_segment`; simplify `reset()`; new `attachment_ids()`),
  `conversation.py` (new `active_window()`; `save()` persists the window),
  `compaction.py` (latest-only rebuild), `archive.py` (`latest_summary()`,
  `attachment_ids()`, `summary_mode` on the index line; dead `write_final`
  removed), `server.py` (retention reordered after the Session and pointed at the
  record), `app.js` (compact note, `historyCursor`).

* **Migration is automatic.** An existing old-format transcript (`[system,
  summary, tail…]`) loads and rebuilds correctly: `active_window()` strips the
  system and summary, and the newest `summaries/NNNN.md` is re-added. The file is
  rewritten to the window-only format on the first turn that persists; until then
  it stays old-format on disk but rebuilds correctly on every start. Nothing is
  lost — the head is already in its segment.

* **One known UI gap** — see *Scroll-back → Known gap*. Self-healing on reload;
  accepted rather than trading away position-holding.

* **A bounded, benign race.** `/transcript` reconstruction reads the archive while
  a concurrent compaction seals; the window in which a just-sealed head is
  momentarily in both the segment and the not-yet-rebuilt context is microseconds
  (`_maybe_compact` passes the token count in, so `_estimate` is skipped), and any
  duplication self-heals on the next resync. Not worth locking out the slow
  summarisation call to close it further.

## Out of scope

* Knowledge distillation (separate design, 12-30 note) — unaffected; it reads
  sealed segments, which this design keeps, and raw segments are
  summary-policy-independent.
* Purge/erasure tooling — explicitly deferred; reset is not purge.
* Size-triggered sealing — compaction-only, bounded by 256k × 0.8.
* Switching the summary policy from incremental to cumulative — deliberately
  deferred; the `summary_mode` marker keeps that door open.