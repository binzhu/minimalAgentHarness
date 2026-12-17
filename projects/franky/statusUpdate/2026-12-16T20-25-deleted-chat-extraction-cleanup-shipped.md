# Deleted chat extraction and weekly cleanup — shipped

**Date:** 2026-12-16 20:25 PST

## What changed

- Deleted chats stay in the knowledge extraction set until a pass finishes.
- When a deleted chat's extraction returns `ok` or `empty`, its chat entry is
  marked `extracted: true`.
- A weekly no-model pass runs at `knowledge.cleanup_day` / `knowledge.cleanup_at`
  (default Sunday 03:00). It removes the transcript, uploads and memory archive
  of every deleted, extracted chat, clears its knowledge checkpoint, and removes
  its chat list entry.
- File errors leave the entry in place so the next weekly run retries it.

## Config

Under `knowledge` in `config/server.json`:

```json
"cleanup_day": "sunday",
"cleanup_at": "03:00"
```

`cleanup_day: ""` or `cleanup_at: ""` disables the pass.

## Files

New:
- `miniagent/server/chat_cleanup.py` — file deletion and index purge.

Changed:
- `miniagent/server/chats.py` — `extracted` flag, `all_extractable()`,
  `deleted_extracted()`, `mark_extracted()`, `forget()`.
- `miniagent/server/knowledge_catchup.py` — deleted chats in catch-up, mark on
  completion, weekly cleanup pass and state.
- `miniagent/config.py`, `config/sample.server.json`, `config/README.md`,
  `README.md` — cleanup settings and docs.
- `miniagent/server/server.py` — start the worker when only cleanup is enabled.

## Verification

- `python3 -m py_compile` over changed modules: pass.
- `tests.miniagent.server.test_chats`, `tests.miniagent.knowledge.test_knowledge`:
  39 tests, pass (new coverage for deleted extraction, mark, cleanup, config).
- Live `config/server.json` parses with defaults; `miniagent.server.server`
  imports.
