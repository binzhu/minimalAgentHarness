# Status Update — the chat survives a restart, and summarises itself at 80%

**Date:** 2026-12-01 10:12 PST
**Repo:** `~/diyAgentHarness` (branch `main`; at the time of writing this work was uncommitted — it is committed now)
**Status:** implemented and verified — with stub tests, with the real model, and
on the running server (`http://10.20.30.170:8765`, pid 67767).
Previous note: `statusUpdate/2026-11-30T10-03-date-in-prompt-and-restart.md`.

---

## 1. The trigger

Two requests, in one breath:

1. one **persistent main conversation**, stored in a file, so the chat survives a
   server restart;
2. **auto compaction at 80% of the context**, summarising the conversation into
   high-level content and continuing from that summary.

The refactor had already left the seams for (1) — `TranscriptStore.load/save`,
`NullTranscriptStore`, `Conversation(agent, chat_id, store)` — and the pieces
for (2) — `context_report()`, `estimate_tokens()`, a provider that can be
called directly. This note is what filled them in, and how the two interact.

---

## 2. Decisions

### 2.1 One JSON file per chat, written after the turn, never during it

`FileTranscriptStore` writes `.miniagent/transcripts/<chat-id>.json`: whole
file, temp name, `os.replace` into place, so a crash mid-write leaves the
previous transcript intact rather than a truncated one that cannot be loaded.

The save point matters more than the format. Saving after **every turn** (and
after a reset) is what makes a stored transcript always sendable: no assistant
message is left waiting for a tool result that never arrived. Persisting per
message would be the obvious alternative and would produce exactly that broken
state on a kill.

Chat ids are slugged into a filename (`[^A-Za-z0-9._-]` → `-`, 64 chars,
`default` when empty), so `Conversation(agent, "alice", store)` is a second file,
not a path traversal.

### 2.2 Attachments: ids in the transcript, bytes in the upload store

Messages already carry `{"type": "image", "id": "…"}` rather than base64, so
history costs kilobytes. Two additions make that work across a restart:

- `UploadStore._index()` rebuilds one entry from disk on first use (sniff the
  file, `fmt.load`), so an id from a previous process still resolves — lazily,
  because re-loading every Office file at startup would mean a LibreOffice run
  per file;
- `UploadStore.retain(ids)` prunes everything the restored transcript no longer
  names, replacing the old "purge everything at startup" rule that existed
  because nothing could survive the process anyway.

`retain` skips `{id}.pdf` when the original `{id}.docx` is still there: the
converted copy has the same stem, so keeping by stem keeps both and deleting by
stem deletes both — which is what a reset wants.

### 2.3 Compaction is a message rewrite, not a second conversation

`Compactor.compact(messages)` replaces the older messages with **one user
message** whose text starts `[summary of the earlier conversation …]`, and
keeps the system message plus the last few messages verbatim.

Alternatives considered and rejected:

- **Put the summary in the system message.** Stronger for the model and better
  for the prefix cache, but `_refresh_system_prompt()` owns that message
  (`base + date`), so it would need a new field on `Agent` and the summary would
  be invisible in `/transcript`. A labelled user message is honest to both the
  model and the person reading the log, and costs nothing in the harness.
- **Truncate instead of summarise.** Free and exact, and it throws away the
  decisions rather than the noise.
- **Summarise in the background after the turn.** The turn would end sooner,
  but the next request might already be the one that is too big, and the
  transcript would change while a client thought it was idle.

### 2.4 Cut the tail on a `user` message

The tail boundary is searched **forward** from `len(messages) - keep_tail` to
the next `user` message. Cutting backwards, or at an arbitrary index, can leave
a `tool` message without the assistant call that asked for it — a transcript
every OpenAI-compatible server rejects. A `user` message is the only boundary
that is always safe.

### 2.5 Compact at the start of the turn, under the turn lock

`Session._turn` calls `_maybe_compact()` before `agent.run()`:

- the request about to be sent is the one that would have been too big;
- a transcript restored from disk is trimmed before it is ever sent again;
- nothing is mid-flight, and `_busy` keeps a second turn out while the
  transcript is rewritten;
- a turn never waits for a summary at its end.

The rollback boundary (`turn_start`) is taken **after** compaction, because the
list it indexed into has been replaced.

One pass per turn, not a loop to convergence: each pass costs a model call, and
a transcript that is still over budget after one pass is a sign the configured
budget is unrealistic, not a sign to keep calling the model.

### 2.6 The briefing request is capped, and a failure changes nothing

The transcript is rendered as labelled blocks (`--- user ---`, tool calls
inlined, attachments as one-line markers), each message capped at 4,000 chars,
and the whole thing capped at `2 × limit_tokens` chars — keeping the opening
block (the goal) and as much recent history as fits, with an explicit
`--- N messages omitted ---` marker. Summarising a too-big transcript must not
itself become a too-big request.

If the summariser raises, the exception is caught in the session, reported as
an `error` event, and the transcript is left untouched.

### 2.7 A new `compact` event, and why `_turn_seq` moves with it

Clients hold a rendered transcript; after compaction it no longer matches the
server. The session emits `compact` with the before/after counts and token
estimates, and the page simply re-reads `/transcript`.

That re-read resumes from `since` = the start of the current turn, so
`_maybe_compact` advances `_turn_seq` past its own event. Without that, a
resync would replay `compact`, which would trigger another resync: a loop.

---

## 3. What changed

| File | Change |
|---|---|
| `miniagent/compaction.py` | **new.** `Compactor` (threshold, tail cut, summarise, in-place replace), `Compaction` (event payload), the briefing renderer, `DEFAULT_CONTEXT_TOKENS = 8192`, `COMPACT_AT = 0.8`, `KEEP_TAIL = 8`. |
| `miniagent/conversation.py` | `FileTranscriptStore` (atomic write, empty save deletes, corrupt file loads as empty), `Conversation.attachment_ids()`, `_slug()`. |
| `miniagent/session.py` | `compactor=` parameter, `_maybe_compact()` and its two events, turn boundary after compaction, `/status` exposes `context.limit_tokens` and `context.compact_at`, shutdown message no longer claims the context is discarded. |
| `miniagent/server.py` | `--context-tokens` (default `MINIAGENT_CONTEXT_TOKENS` or 8192, `0` disables); conversation built on `FileTranscriptStore(runtime/transcripts)`; `uploads.retain(ids)` instead of `purge()`; banner lines `resumed: N messages from …` and `context: compacting at …`. |
| `miniagent/attachments/store.py` | `retain(ids)`, lazy `_index()` for ids from a previous process, `purge()` = `retain(())`. |
| `agentctl.py` | `--context-tokens` on `start`/`serve`/`restart`, forwarded to the server. |
| `miniagent/web/app.js` | `compact` added to the listened events (re-read the transcript), `/context` note shows the compaction point. |
| `miniagent/__init__.py` | exports `Compactor`, `Compaction`, `FileTranscriptStore`, `DEFAULT_CONTEXT_TOKENS`. |
| `README.md` | tree, "persistence is one file", "history that survives a restart", "auto compaction", `--context-tokens`, and the left-out list (context management is no longer left out). |

---

## 4. Verification

Stub provider, no model contact (script, then deleted):

- store: round trip, no `.tmp` left behind, empty save deletes the file, corrupt
  JSON loads as `[]`, `../../etc/passwd` stays inside the directory;
- compactor: 79 < 80 ≤ threshold, `limit_tokens=0` disables, system kept,
  summary is second and labelled, tail byte-identical, small transcript is a
  no-op, a tail that would start on a tool result moves to the next user,
  `RuntimeError` from the summariser leaves the transcript untouched, briefing
  within budget with an omission marker;
- session: `compact` emitted before `start`, turn still ends in `turn_end`,
  transcript begins with the summary, file on disk equals `agent.messages`;
- store across processes: a fresh `UploadStore` on the same directory resolves a
  previous id, `retain` removes exactly the unreferenced file;
- standalone server: a hand-written transcript plus an image is resumed
  (`/transcript`, `/image/<id>` 200), `/status` reports 1000/800, banner says
  `resumed: 3 messages`.

Real model (`gemma4:12b`), temp server on `127.0.0.1:8799`, budget 400:

- 762 tokens before the turn, compaction fired, the model wrote a summary
  (`### Goal` / `### Facts`), the tail stayed verbatim, the turn answered
  `2 + 2 is 4.` in 10.0 s.

Running server, restarted onto the new code with `--context-tokens 32768`:

- one turn (`what is 2+2?`) wrote `.miniagent/transcripts/default.json` (1,176 B);
- `agentctl restart` logged `resumed: 3 messages from …` and `/transcript` still
  held the exchange;
- banner: `context: compacting at 26,214 of 32,768 tokens`; `/status` agrees.

Not verified: the browser. The page's `compact` handler and the extra `/context`
line compile (`node --check`) but were never rendered — no browser here.

---

## 5. Costs and limits, stated plainly

- **One extra model call per compaction**, plus the latency of rewriting the
  transcript at the start of that turn.
- **Summaries lose detail.** That is the trade; the tail and the goals survive,
  and tool output is the first thing dropped.
- **The window is a guess unless you set it.** `chars / 4` is an estimate, and
  `--context-tokens` must not exceed what the model server actually serves.
  This box reports `context_length: 262144`, but 32k is a *working budget*: the
  chat stays fast and compaction happens at a point a person can live with.
- **One chat.** `FileTranscriptStore` is per chat id; the server passes
  `"default"`. A chat list, and accounts, are a `ChatRegistry` and a store keyed
  by account away — neither needs the loop, the server, or this file's callers
  to change.
- **Pre-feature history is gone.** The 5 messages the previous process held were
  never written anywhere, by design of the old default.

---

## 6. TODO

- Browser check of the `compact` redraw and the `/context` budget line.
- A chat registry: `{id: Session}` behind `/transcript?chat=`, one file per chat
  already works.
- Accounts: a `TranscriptStore` that takes an owner, and an upload store per
  owner (ids are global today).
- Token-accurate accounting, if a tokenizer ever becomes acceptable.
