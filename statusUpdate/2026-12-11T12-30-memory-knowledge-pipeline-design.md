# Memory-knowledge pipeline — design note

Date: 2026-12-11 (Fri)
Builds on: `2026-12-11T05-34-compaction-archive-and-scrollback-design.md` (the
archive system, now implemented in `miniagent/archive.py`).

## The gap this fills

The archive system preserves *what was said* — every dropped message, verbatim,
in numbered segments. But a transcript is not knowledge. When the agent needs
to remember that "the user's RX 6800 has 16 GB VRAM" or "Beebe Bridge books on
a nine-month rolling window", it currently has to re-derive it by re-reading
segments or relying on the live summary. That is Hermes's learning-loop gap:
transcript memory vs. knowledge memory.

This note designs the second layer: **distilled knowledge derived from the
archive, stored beside it, injected into the prompt, and searchable.**

## Core rule

**Knowledge is derived, never primary.** The archive stays the source of truth.
Every knowledge entry carries the `seq` range of the segment(s) it came from,
so any entry can be traced back to the exact messages it was distilled from.
If distillation is wrong, the damage is bounded and correctable — the raw
material is never lost.

## Layout

One directory per conversation, beside the existing archive:

```
memory/<chat id>/
  archive/0001.jsonl        # existing: dropped messages
  summaries/0001.md         # existing: compaction summary
  index.jsonl               # existing: one line per segment
  knowledge/
    0001.jsonl              # one entry per line, append-only
    index.jsonl             # one line per entry (id, topic, seg range, updated)
```

`knowledge/0001.jsonl` — append-only, one JSON object per line:

```json
{"id": "k-0001", "kind": "fact", "topic": "hardware",
 "text": "User's GPU is an RX 6800 with 16 GB VRAM; local LLM advice must respect this.",
 "from_seg": 1, "to_seg": 1,
 "created": "2026-12-11T12:00:00Z", "updated": "2026-12-11T12:00:00Z",
 "superseded_by": null}
```

Entry kinds (small closed set, like the effort levels):

* `fact` — a durable statement about the world or the user ("Deception Pass
  caps some loops at 25 ft", "user lives near Seattle").
* `preference` — how the user wants things done ("wants concise answers",
  "prefers Ollama over cloud for privacy").
* `decision` — a choice that was made and should not be relitigated
  ("archive survives `--context-tokens 0`: decided, documented").
* `lesson` — a procedure or gotcha learned the hard way ("the compaction
  window eats messages sent during it; fixed in 4ebc072").

No embeddings, no vector store, no RAG — same philosophy as the archive:
JSONL that `grep` works on, plain files, auditable.

## The pipeline

Three stages, each a pure function of the archive:

### 1. Distil (write path)

Runs **after a successful compaction**, same trigger as the archive write —
one housekeeping moment, not a clock. Input: the segment just written plus
the summary. Output: candidate entries.

Mechanism: one `provider.complete()` call with a fixed extraction prompt over
the rendered segment (reusing `compaction._render()`'s budgeting). The prompt
asks for at most N entries (say 8) in the JSON shape above, or nothing.

Why after compaction and not per-turn: per-turn distillation would pay a model
call on every message and distill noise; compaction already proves the stretch
of conversation was significant enough to summarise, and the segment boundary
is a turn boundary, so entries never straddle half-thoughts.

Failure policy mirrors the archive: **distillation failure never blocks
compaction and never blocks the turn.** The summary is already on disk; a
failed distil logs and moves on. Knowledge is best-effort by design — the
archive is the guarantee.

### 2. Index (merge path)

Append-only entries accumulate duplicates and contradictions. The index line
per entry exists so the merge step can reconcile without re-reading content:

* **Dedupe:** same `topic` + near-identical `text` → keep the newer, mark the
  older `superseded_by`.
* **Contradict:** same `topic`, conflicting `text` → the newer entry wins
  (`superseded_by` chain), because recency is the only signal we have.
* **Expire:** entries older than a threshold with no reinforcement get a
  `stale: true` flag (not deleted — nothing is ever deleted, same rule as the
  archive).

Merge runs on a schedule (cron, or every K compactions), over the index only —
cheap, no model call except for the contradiction checks, which are batched.

### 3. Inject + search (read path)

* **Inject:** the live prompt gains one section: the top-K knowledge entries
  (K ≈ 15), newest-first within topic, selected by a cheap keyword match
  against the current conversation's recent text. This is *not* RAG — no
  embeddings, just grep-grade matching over a few hundred short lines. The
  injection is capped by characters (say 2 KB) so it can never crowd out the
  tail.
* **Search:** one server tool, `search_knowledge(query, topic, kind)`, grepping
  `knowledge/*.jsonl` and returning matches with their `from_seg`/`to_seg` so
  the agent can pull the original messages via the existing archive path when
  an entry needs context. Same post-sandbox timing as `search_archive`:
  ~1000 entries × ~200 bytes is trivial.

## Relationship to the existing pieces

| Piece | Role | Changed? |
|---|---|---|
| `archive/NNNN.jsonl` | source of truth, verbatim | no |
| `summaries/NNNN.md` | compaction summary, prompt fuel | no |
| `index.jsonl` (segments) | segment map | no |
| `knowledge/0001.jsonl` | distilled entries | **new** |
| `knowledge/index.jsonl` | entry map for merge | **new** |
| `Compactor.compact()` | calls distil after archive write | **one hook** |
| `Session._maybe_compact()` | unchanged | no |
| prompt builder | injects top-K knowledge section | **one hook** |
| tools | `search_knowledge` added | **new tool** |

## Invariants

1. **Archive is primary.** Knowledge entries are always traceable to a segment
   range; deleting knowledge is always safe, deleting an archive segment is not.
2. **Append-only.** Entries are never edited in place; supersession is a
   pointer (`superseded_by`), staleness is a flag. Same rule as segments.
3. **Best-effort, never blocking.** Distil failure cannot break compaction or
   a turn; inject failure falls back to no knowledge section.
4. **Bounded prompt cost.** The knowledge injection is character-capped and
   selected by cheap matching; it can never dominate the context.
5. **No new infrastructure.** No cron-only jobs beyond what exists, no vector
   store, no embeddings, no network calls beyond the existing provider.

## Open decisions

1. **Distil trigger granularity.** After every compaction (proposed) vs. every
   K compactions vs. manual. Every compaction is simplest and matches the
   archive; the cost is one extra provider call per compaction.
2. **Per-chat vs. global knowledge.** Per-chat keeps it simple and private;
   a global `memory/shared/knowledge/` would let facts learned in one chat
   serve another (the "user has an RX 6800" fact is not chat-specific).
   Proposal: per-chat files now, a `shared` chat id later — the layout already
   supports it since knowledge lives under `memory/<chat id>/`.
3. **Who writes entries.** Model-extracted only (proposed, simplest) vs. also
   an explicit `remember(...)` tool the agent can call. The tool is now
   planned as item 10 (proactive memory writing) in
   `2026-12-11T12-45-planned-work-priority-and-sizing.md` — the Muse
   pattern: memory is kept updated during the conversation, not only at
   compaction. Deferred to phase 2 but no longer open-ended.
4. **Injection selection.** Keyword match (proposed) vs. topic-tagged recall
   (entries carry topics, prompt includes recent topics). Topics are already
   in the entry shape, so this is nearly free to add later.

## Build order

1. `miniagent/knowledge.py` — entry shape, append, index, supersede (pure
   file logic, testable without a model).
2. Distil hook in `Compactor.compact()` — extraction prompt + parse + append.
3. `search_knowledge` tool in `config/tools.json` + implementation.
4. Prompt injection in the prompt builder — top-K section, char-capped.
5. Merge/schedule pass — dedupe + contradict + stale (cron or every-K).
6. README section documenting the layout and the invariants.

Steps 1–3 are the minimum useful loop; 4 is where it starts changing answers;
5 is what keeps it from rotting.
## Extension (planned, item 10): proactive memory writing

Inspiration: Muse (Meta) keeps its memory updated *continuously* by the agent
itself, not only when compaction happens — users report it "remembers" better
mid-conversation as a result. Our phase-1 distil only fires after compaction,
so facts learned in a long stretch before the first compaction are invisible
to the knowledge layer.

Planned shape (small, on top of the store above):

* **`knowledge_write` server tool** — the agent appends an entry directly
  (same JSONL shape, `kind` set by the agent, `from_seg`/`to_seg` = null or a
  "live" marker since it didn't come from a segment). Same invariants:
  append-only, traceable, best-effort.
* **End-of-turn distil trigger** — optionally run the same extraction prompt
  over the last few turns at turn end (cheap model call, or only when the turn
  contained a tool result / user correction), instead of waiting for
  compaction.
* **Policy guard** — cap entries per turn and dedupe against the index before
  append, so proactive writing can't flood the store.

Design notes: this inverts the "compaction is the only housekeeping moment"
rule, so it needs the turn-lock discipline `Session._maybe_compact()` already
uses. It also raises the stakes on open decision 2 (per-chat vs. shared):
proactive writes are exactly where cross-chat facts ("user has an RX 6800")
get created.
