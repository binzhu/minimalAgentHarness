# Memory knowledge distillation — shipped

**Date:** 2026-12-15 19:21 PST
**Design:** `2026-12-15T19-18-memory-knowledge-distillation-design.md`

## What shipped

A user-global knowledge memory in `users/<user>/memory/knowledge/` — shared
across all of that user's chats — with a single folder for both tiers:

```
knowledge/
  entries.jsonl   # append-only raw log, one entry per line
  index.jsonl     # derived snapshot (active/superseded, reinforcements, last_used)
  hot.md          # capped always-injected bullets + manual pins
```

Entry kinds are `fact`, `preference`, `decision`, `lesson`; `chat_id` is
provenance only (no scope filter). Repeated observations reinforce, changed
values supersede via a `previous` chain, and `index.jsonl` rebuilds itself from
the raw log if deleted or out of step. Automatic promotion to `hot.md` covers
explicit entries, reinforced entries (2+) and preferences/decisions, with a
1,600-character cap; manual lines without a `[k-…]` id are preserved as pinned.
Pruning is deferred; `updated`, `as_of` and `last_used` are stored for a later
pass.

### Write paths

- **`knowledge_write` tool** — agent-initiated explicit entry with kind, topic,
  text and optional key/value/unit/as_of; deduped by the store and exposed only
  when bound to a chat (the CLI and sub-agents do not get it).
- **Turn-end extractor** — after a kept turn, a deterministic signal gate
  (memory directives, corrections, personal/stable statements, numbers/dates,
  or an every-6-turn sweep) decides whether to spend a model call. Extraction
  runs on a guarded daemon thread per session, never delays the next turn, and
  writes ≤3 entries with `source="turn"`.
- **Post-compaction distiller** — `Session._maybe_compact()` schedules a
  background distillation of the segment just written plus its summary (≤5
  entries, `source="compaction"`, `from_seg=to_seg=seq`). Hooking in the session
  keeps `agent/` independent of knowledge. If an extraction job is already
  running, the new job is skipped and logged (best-effort).
- **Backfill CLI** — `python3 -m miniagent.knowledge backfill --user <id>`
  distils every summary under `memory/summaries/` and
  `memory/<chat>/summaries/`, skipping segments already having a
  `source="summary"` entry. Also `list` and `rebuild-hot`.

### Read path

- `make_chat` binds the per-chat `KnowledgeService`, adds the two tools to the
  chat's toolbox, and wraps the existing `agent.live_context` so the request's
  trailing message keeps date/step lines and gains the memory block: hot
  bullets plus up to four keyword matches for the latest user text, total
  capped at 2,048 characters. Injection failures fall back to the base live
  context.
- **`search_knowledge` tool** — keyword search over the active index with
  topic/kind/limit filters, provenance in results, and `last_used` stamped on
  hits. No embeddings, no new dependency.

## Files

New package `miniagent/knowledge/`:
- `store.py` — entries/index/hot, upsert/supersede/reinforce, search, pins.
- `extract.py` — prompts, transcript rendering, tolerant JSON parser, signal gate.
- `prompt.py` — ranking, bullet/injection rendering and caps.
- `service.py` — per-chat write/read hooks, signal gate call, backfill.
- `tools.py` — per-chat Toolbox binding.
- `__main__.py` — backfill/list/rebuild-hot CLI.

Touched:
- `miniagent/agent/archive.py` — public `Archive.segment(seq)`.
- `miniagent/agent/tools.py` — `Toolbox.replace()`; knowledge schemas optional.
- `miniagent/server/userdata.py` — `knowledge(user_id)` path.
- `miniagent/server/session.py` — optional service, turn/compaction background hooks.
- `miniagent/server/server.py` — per-chat service, live-context wrapper, tool binding.
- `config/tools.json` — `knowledge_write` and `search_knowledge` schemas.
- `README.md` — durable-knowledge section and user tree.
- `projects/franky/projectTracker.md`, `projectstate.md` — items 8/10 recorded shipped.

## Verification

- `python3 -m py_compile` on all new/changed modules and the new test file: pass.
- `python3 -m unittest tests.miniagent.knowledge.test_knowledge -v`: 14 tests,
  pass (store upsert/reinforce/supersede, index rebuild + corrupt-line
  tolerance, search/filters/record_use, hot cap/pins, parser, signal gate,
  injection cap, tool commands, turn + compaction hooks, backfill + skip).
- Existing suites: gmail 27, cron 13, push 15 — all pass.
- Import/binding smoke test: `build_toolbox` builds without the optional
  knowledge tools, `bind_knowledge_tools` adds them, tool calls round-trip and
  invalid kinds return an `ERROR:` string.
- `config/tools.json` parses with 13 tools including both knowledge schemas.

Not done in this pass:
- No live server restart and no live model extraction call. The existing
  summaries were not backfilled yet; run the CLI above when the local provider
  is up.
- No `/memory` review UI; `hot.md` is hand-editable on disk and pruning is
  deferred.
- Extraction uses the chat's provider (streaming provider object; the call
  itself passes no delta handler). If local model contention between the
  background extractor and the next turn becomes an issue, the next lever is a
  separate smaller/non-streaming extraction provider knob.
