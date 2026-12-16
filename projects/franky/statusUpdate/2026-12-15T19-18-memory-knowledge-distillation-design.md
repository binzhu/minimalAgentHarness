# Memory knowledge distillation — design

> **Scheduling update (2026-12-15 20:45):** the shipped trigger is no longer a
> signal-gated turn hook or a post-compaction distiller. A per-chat checkpoint
> drives whole-chat extraction after 5 minutes idle, at startup, and daily at
> 03:00. See `2026-12-15T20-45-knowledge-scheduling-shipped.md`.

Date: 2026-12-15 19:18 PST
Builds on: `2026-12-11T12-30-memory-knowledge-pipeline-design.md` (phase-1
layout and invariants) and `2026-12-14T16-45-multi-chat-per-user.md` (chats
are now separate conversations with their own transcripts and archives).
Decisions here supersede the open questions in the 12-11 note.

## Goal

The agent keeps a durable, mostly automatic memory of facts, numbers,
preferences, decisions and lessons. It writes them as the conversation happens
(not only when compaction runs), surfaces the important ones in every chat,
and can search the rest when a query needs them. Knowledge is shared across all
of one user's chats: each chat already carries its own live context, while
"the user has an RX 6800 with 16 GB VRAM" is a property of the user, not the
chat it happened to be mentioned in.

## Core decisions

1. **One user-global store, no scope field.** Everything lives under
   `users/<user>/memory/knowledge/` and is visible in every chat of that user.
   `chat_id` is stored as provenance (which chat it came from), never as a
   visibility filter. A `scope` field can be added later; absent means global.
2. **Knowledge is derived, never primary.** Entries carry `chat_id`,
   `from_seg`/`to_seg` (for segment-derived entries) and `source`, so an entry
   traces back to the summary, archive segment or turn it came from. The
   archive and summaries stay the source of truth.
3. **Two tiers in one folder.** Hot memory is a single small markdown file
   (`hot.md`) always injected; cold memory is an append-only JSONL log
   (`entries.jsonl`) with a derived snapshot (`index.jsonl`) for upsert,
   search and promotion. No embeddings, no vector store, no new dependency.
4. **Mostly automatic, proactive writes.** Three writers: an explicit
   `knowledge_write` tool during a turn; a signal-gated turn-end extractor
   running off the turn thread; and a post-compaction distiller as backstop.
   A one-shot CLI backfills the existing summaries.
5. **Auto-promotion is on.** Global entries that are explicit, reinforced
   (observed more than once), or of kind `preference`/`decision` are promoted
   into `hot.md`, capped at 1,600 characters. Pruning is deferred; `updated`,
   `as_of` and `last_used` are kept so a prune pass needs no schema change.
6. **Failure is non-blocking.** Extraction and promotion are best-effort:
   a failed model call, parse or write is logged and never fails a turn or a
   compaction. Tool calls still return an error string to the model.

## Layout

```
users/<user>/memory/knowledge/
  entries.jsonl   # append-only raw log: one full entry per line, never edited
  index.jsonl     # derived snapshot: one line per entry with active/superseded,
                  # reinforcements, explicit, last_used; rebuildable from entries
  hot.md          # generated hot bullets + manual pinned lines; capped
```

The store file lives beside the user's memory root (which for the legacy chat
also holds that chat's `archive/`, `summaries/`, `index.jsonl`). New chats keep
their archives under `memory/<chat>/`; knowledge is deliberately one level up so
it is shared by all of them.

### Entry shape

Raw line in `entries.jsonl`:

```json
{"id": "k-0001", "kind": "fact", "topic": "hardware",
 "key": "hardware.gpu", "text": "User's GPU is an RX 6800 with 16 GB VRAM.",
 "value": "RX 6800", "unit": null, "as_of": null,
 "chat_id": "binzhu", "from_seg": 3, "to_seg": 3,
 "source": "compaction", "created": "2026-12-15T19:00:00Z",
 "updated": "2026-12-15T19:00:00Z",
 "previous": null, "explicit": false}
```

* `kind` — closed set: `fact`, `preference`, `decision`, `lesson`.
* `topic` — coarse label (`hardware`, `books`, `git-policy`, ...).
* `key` — stable upsert handle (`entity.attribute`). If the model omits it,
  the store derives one from topic + normalized text.
* `value`/`unit`/`as_of` — optional structured fields for numbers and
  time-bound facts; `text` remains the readable sentence.
* `previous` — the entry id this observation supersedes/reinforces.
* `explicit` — true for tool writes and user memory directives.

`index.jsonl` adds the derived state: `active`, `superseded_by`,
`reinforcements`, `explicit`, `last_used`. It is rediscovered from
`entries.jsonl` whenever it is missing or out of step with the raw log.

### Upsert, supersede, reinforce

`KnowledgeStore.write()` finds an active entry by exact `key`, or by same
`topic` and normalized text (or token overlap ≥ 0.8). If found:

* same/near-identical text → append a new entry with the old key and
  `previous = old.id`; the older is marked `superseded_by`, and the new entry
  copies `reinforcements + 1` and ORs `explicit`.
* same key, different text → same chain, but `reinforcements` resets to 1
  (the newer statement wins; `as_of`/`updated` show when).

Otherwise the entry is new. Raw entries are never rewritten; the supersession
graph is enough to reconstruct the current state.

### Hot tier

`hot.md` is regenerated after every store change from active entries that are
`explicit`, `reinforcements >= 2`, or of kind `preference`/`decision`, ordered
by explicit → kind → reinforcements → recency, fitting a 1,600-character cap.
Lines look like `- [k-0001] User's GPU is an RX 6800 with 16 GB VRAM.`
Manual lines without an id are preserved under a `# Pinned` heading. Hot
entries are global by construction.

## Write path

### 1. `knowledge_write` tool

Schemas in `config/tools.json`; implementation bound per chat after the agent
is built (it needs the user/chat identity). Parameters: `kind`, `topic`,
`text`, optional `key`, `value`, `unit`, `as_of`. Writes are explicit by
default, deduped/capped by the store, and rejected with a short error if
`kind`/`text` are invalid.

### 2. Signal-gated turn-end extractor

After a kept turn ends and the transcript is persisted, a background daemon
(`Session._spawn_knowledge`, one job per session, skipped if still busy) gets
a snapshot of the turn's messages. A deterministic gate decides whether to
spend a model call: memory directives ("remember", "don't forget", "always",
"never", "prefer", "decided"), corrections ("actually", "no, ... instead"),
stable numbers/dates/units/identifiers, or a periodic sweep every 6 turns.
The extractor prompt asks for at most 3 concise entries as JSON, or `[]`; the
store applies them with `source = "turn"`, `from_seg = to_seg = null`,
provenance `chat_id`. The extractor may mark an entry `explicit` when the
user directly asked to remember it.

### 3. Post-compaction distiller (backstop)

`Session._maybe_compact()` hands the freshly written segment number, the
segment messages (via `Archive.segment(seq)`) and the summary to the service
after compaction succeeds. Extraction asks for at most 5 entries with
`source = "compaction"`, `from_seg = to_seg = seq`. The hook runs off the
turn thread and never alters compaction's success or failure. Hooking in the
session (not `Compactor`) keeps the dependency direction one-way: knowledge
depends on the archive/provider; the agent layer does not know knowledge
exists.

### 4. Backfill CLI

`python3 -m miniagent.knowledge backfill --user <id>` walks the user's
summary files (`memory/summaries/` for the legacy chat and
`memory/<chat>/summaries/` for newer chats), skips segments already
backfilled, and distils each with `source = "summary"`,
`from_seg = to_seg = seq`, provenance `chat_id`. Also exposes `list` and
`rebuild-hot`.

## Read path

* **Injection.** `make_chat` wraps the agent's existing `live_context` so the
  request's trailing live-context message keeps the date/step lines and gains
  a memory section: the hot bullets, plus up to 4 keyword-matched active
  entries for the latest user text, capped at 2,048 characters total. It is
  appended after the conversation, never stored, and keeps the earlier prefix
  cache-friendly. Injection failure falls back to the base live context.
* **Search tool.** `search_knowledge(query, topic?, kind?, limit?)` greps the
  active index with cheap token matching (no embeddings), returns
  `[id] kind/topic (as of ...; chat ...; segment ...): text`, and records
  `last_used` on hits.

## Modules and wiring

```
miniagent/knowledge/
  store.py    entry shape, append, derived index/rebuild, upsert, search, hot
  extract.py  extraction prompts, transcript rendering, tolerant JSON parser
  prompt.py   keyword ranking and injection/bullet rendering with caps
  service.py  per-chat writer/reader hooks, signal gate, backfill helper
  tools.py    Toolbox binding for knowledge_write/search_knowledge
  __main__.py CLI: backfill, list, rebuild-hot
```

Touched existing files:

| File | Change |
|---|---|
| `miniagent/agent/archive.py` | public `segment(seq)` reader |
| `miniagent/agent/tools.py` | let per-chat tools fill optional knowledge schemas |
| `miniagent/server/userdata.py` | `knowledge(user_id)` path |
| `miniagent/server/session.py` | optional service, compaction hook, async turn hook |
| `miniagent/server/server.py` | build service per chat, wrap live context, bind tools |
| `config/tools.json` | two tool schemas |
| `README.md` | short knowledge layout/storage section |
| `projects/franky/projectTracker.md`, `projectstate.md` | mark items 8/10 shipped |

## Invariants

1. Raw entries are append-only; supersession is a `previous` chain; deleting
   `index.jsonl` or `hot.md` never loses knowledge.
2. Every segment-derived entry traces to `(chat_id, from_seg, to_seg)`.
3. Hot injection and total injection are character-capped and can never
   dominate the context; a failed injection leaves the base live context.
4. Extraction never blocks a turn or a compaction; one background job per
   session, failures only logged.
5. All knowledge of a user is shared across that user's chats; `chat_id` is
   provenance only.
6. No embeddings, vector store or new pip dependency.

## Open later

* **Auto-distil tuning.** The signal gate and every-6-turn sweep are a first
  cut; adjust from logged extraction results.
* **Pruning/expiry.** Fields exist (`updated`, `as_of`, `last_used`); a cron
  or every-K-compactions pass can supersede stale entries and cap the store.
* **Review UI.** `hot.md` is hand-editable and `/documents` or a future
  `/memory` page can edit `entries`/pins. Not in this slice.
* **Scope.** If chat-local facts become necessary, add optional `scope`
  (absent = global) and filter; no migration needed.
