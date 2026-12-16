# Knowledge scheduling — shipped

**Date:** 2026-12-15 20:45 PST
**Design:** `2026-12-15T19-18-memory-knowledge-distillation-design.md`
**Previous ship:** `2026-12-15T19-21-knowledge-distillation-shipped.md`

## What changed

Knowledge extraction no longer runs after every turn or after compaction.

- A chat is read as a whole: archived segments plus the live transcript file,
  deduplicated by message identity.
- Each chat has a checkpoint naming the last message a completed pass covered.
  The checkpoint advances even when the model saves nothing; a failed model call
  leaves it unchanged for the next pass.
- The first pass for a chat has no checkpoint, so it processes the whole history
  once.
- Extraction runs after 5 minutes without a turn, once at server startup, and
  daily at 03:00. Startup covers messages from a process that stopped before an
  idle timer fired; the daily pass covers chats that never go quiet.
- Compaction has no separate knowledge hook. Its archived segments are part of
  the next scheduled read.
- The signal-gated per-turn extractor is no longer used by the session.

The schedule is global and configured under `knowledge` in
`config/server.json`:

```json
"knowledge": {
  "enabled": true,
  "inject": true,
  "idle_minutes": 5,
  "startup_catchup": true,
  "daily_at": "03:00"
}
```

`enabled` is the master switch; `inject` only controls the live-context block.
`idle_minutes: 0` disables the idle timer and `daily_at: ""` disables the daily
pass. The explicit `knowledge_write` and `search_knowledge` tools remain bound
only when knowledge is enabled.

## Layout

New per-user file beside the existing store:

```
users/<user>/memory/knowledge/
  entries.jsonl
  index.jsonl
  hot.md
  checkpoints.json   # {chat_id: {hash, time, updated}}
```

## Files

New:
- `miniagent/knowledge/checkpoint.py` — per-chat checkpoints, atomic writes,
  shared path locks.
- `miniagent/knowledge/history.py` — message identity, checkpoint slicing,
  oldest-first batching.
- `miniagent/server/knowledge_history.py` — reads archive + live transcript,
  deduplicates, oldest-first.
- `miniagent/server/knowledge_catchup.py` — startup and daily worker.

Changed:
- `miniagent/config.py` — `KnowledgeSettings`, validation for booleans,
  `idle_minutes`, and `HH:MM`/empty `daily_at`.
- `miniagent/knowledge/store.py` — process-wide lock per store root, so chat
  services and the worker cannot lose writes.
- `miniagent/knowledge/extract.py` — one background extraction call at a time.
- `miniagent/knowledge/service.py` — `extract_chat()`, checkpoint advancement,
  per-chat flush lock; removed the turn/compaction hooks.
- `miniagent/server/session.py` — debounced idle timer, cancel on new turn and
  shutdown, `can_extract_knowledge()` for the worker; removed immediate hooks.
- `miniagent/server/chats.py` — `all_live()` for catch-up, adopting legacy
  transcripts without creating empty chats.
- `miniagent/server/server.py` — config wiring, disabled/no-injection paths,
  catch-up worker lifecycle.
- `config/sample.server.json`, `config/README.md`, `README.md` — schedule and
  layout documentation.

## Verification

- `python3 -m py_compile` over all `miniagent/*.py`: pass.
- `python3 -m unittest tests.miniagent.knowledge.test_knowledge`: 20 tests,
  pass. New coverage includes checkpoint slicing, batching, archive/live
  deduplication, empty-result checkpoint advance, failure retention,
  enabled/inject switches, config validation, and startup catch-up.
- Chat index catch-up adoption: new `tests/miniagent/server/test_chats.py`.
- Existing suites: gmail 27, cron 13, push 15 — all pass (76 total).
- `import miniagent.server.server`: pass.
- Live `config/server.json` parses with the new block.

## First live pass

Measured before restart:

| Chat | Messages | Batches |
| --- | ---: | ---: |
| binzhu | 3,382 | 173 |
| binzhu/3b802414 | 2 | 1 |
| binzhuproperty/2faf1d71 | 35 | 1 |
| operator | 76 | 6 |

The first startup after this change processes this backlog once, in the
background, one model call at a time. Checkpoints advance per batch, so a
restart or a provider failure resumes rather than starting over.

## Deployment

Server restarted at 20:47 (pid 77841). Startup catch-up began immediately:
binzhu is processing 3,382 messages in 173 batches; the checkpoint file was
created and advances after each completed batch. The server remains responsive
while the worker runs. No extraction errors were logged in the first minutes.

Not changed: no `/memory` review UI; pruning is still deferred; backfill remains
manual via `python3 -m miniagent.knowledge backfill --user <id>`.
