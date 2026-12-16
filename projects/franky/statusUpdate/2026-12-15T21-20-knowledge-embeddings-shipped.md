# Knowledge embeddings — shipped

**Date:** 2026-12-15 21:20 PST
**Design:** `2026-12-15T19-18-memory-knowledge-distillation-design.md` (superseded
the "no embeddings" invariant; text stays the source of truth)
**Builds on:** `2026-12-15T20-45-knowledge-scheduling-shipped.md`

## What changed

Knowledge ranking is now keyword plus meaning similarity when an embeddings
endpoint is configured. Entries, index, hot tier, checkpoints and tools are
unchanged; vectors are a derived cache in `vectors.jsonl`.

- **Endpoint:** unraid Ollama at `http://10.20.30.82:11434/v1`, model
  `nomic-embed-text` (768 numbers per text, pulled by the Ollama HTTP API,
  CPU only, ~390 MB RAM, 17–31 ms per short text).
- **Config:** `knowledge.embed` in `config/server.json` (`enabled`,
  `base_url`, `model`, optional `api_key`). Off by default; when enabled both
  `base_url` and `model` are required.
- **Write path:** after a store write, any missing or stale active entry is
  embedded and appended/rewritten in the vector cache (best effort).
- **Read path:** injection and `search_knowledge` rank with
  `hybrid_rank()`: keyword score plus `2.0 * cosine`, with a `0.55` minimum
  cosine for a semantic-only match. Any embed failure falls back to keyword
  only.
- **CLI:** `python3 -m miniagent.knowledge embed --user <id>` builds the cache
  for all active entries; `backfill` now passes the knowledge settings so new
  entries get vectors too.

## Layout

```
users/<user>/memory/knowledge/
  entries.jsonl
  index.jsonl
  hot.md
  checkpoints.json
  vectors.jsonl      # derived: {id, hash, model, vector} per active entry
```

## Files

New:
- `miniagent/knowledge/embed.py` — OpenAI-compatible embeddings client,
  cosine, batched requests, `EmbedError`; plain `urllib`, no new dependency.
- `miniagent/knowledge/vectors.py` — vector cache, stale-text/model checks,
  pruning to active ids, similarity map with failure fallback.

Changed:
- `miniagent/knowledge/prompt.py` — `keyword_scores()`, `hybrid_rank()`;
  `rank()` now built on `keyword_scores()`.
- `miniagent/knowledge/service.py` — builds the embedder from settings,
  refreshes vectors after writes, hybrid ranking in injection and search.
- `miniagent/config.py` — `EmbedSettings`, `knowledge.embed` validation.
- `miniagent/knowledge/__main__.py` — `embed` subcommand; backfill passes
  settings.
- `config/server.json`, `config/sample.server.json`, `config/README.md`,
  `README.md` — embed block and docs.
- `tests/miniagent/knowledge/test_knowledge.py` — cosine/hybrid ranking,
  vector cache reuse and failure fallback, config validation.

## Verification

- `py_compile` over changed modules: pass.
- `tests.miniagent.knowledge.test_knowledge`: 23 tests, pass.
- Live vector build for `binzhu`: 423 active entries in ~15 s (13 batches).
- Live endpoint check: 768 dimensions, 17–31 ms per short text, 0 VRAM used.
- Server restart failed once with "another server holds .miniagent/server.pid";
  `agentctl.py start` then started pid 79836 and loaded the new config.
- Live service check with real settings: embedder active, `search_knowledge`
  returned the hardware entries, injection included the "Relevant to this
  conversation" block.

## Notes / open

- `nomic-embed-text` cosine scores are compressed (~0.4–0.76), so the 0.55
  semantic-only threshold is conservative; keyword still leads ranking.
- Injection reads the whole `vectors.jsonl` per request (3.3 MB at 423
  entries); fine at this size, worth splitting if the store grows to thousands.
- Pruning/expiry and `/memory` review UI remain unbuilt.
