# Knowledge embeddings — switch to embeddinggemma

**Date:** 2026-12-15 21:39 PST
**Builds on:** `2026-12-15T21-20-knowledge-embeddings-shipped.md`

## What changed

The embedding model on unraid Ollama changed from `nomic-embed-text` to
`embeddinggemma` (Google, 300M params, 768 dims, 2K context, ~620 MB on disk,
CPU only on unraid, ~22 ms per short text). Licence: Gemma Terms of Use.

- **Model pull:** `embeddinggemma` pulled through the Ollama HTTP API.
- **Config:** `knowledge.embed.model` set to `embeddinggemma` in
  `config/server.json`; `config/sample.server.json` and `config/README.md`
  example updated the same way.
- **Vectors rebuilt:** 674 active entries regraded in ~38 s. The vector cache
  stores the model name per record, so the old nomic records were treated as
  stale and replaced. Old entries are not lost: `entries.jsonl` is unchanged.
- **Threshold:** `SEMANTIC_MIN` lowered from 0.55 to 0.40 in
  `miniagent/knowledge/prompt.py`. embeddinggemma gives lower cosine scores on
  short notes than nomic: related pairs scored ~0.38–0.60, unrelated text
  ~0.30–0.35 in a test of 10 queries against the live store. `SEMANTIC_WEIGHT`
  stays 2.0.

## Verification

- `py_compile` / import check on changed modules: pass.
- `tests.miniagent.knowledge.test_knowledge`: 23 tests, pass.
- Endpoint check: 768 dims, 22 ms per short text, 0 VRAM used.
- Live ranking test with real settings and store: in 10 test queries, related
  queries scored 0.38–0.61 at top; unrelated queries ("my cat's name",
  "favorite pizza topping", "my car insurance renewal", "what is my blood
  pressure", "flight to tokyo next week") scored at most 0.35. With cosine
  alone, the top hit was relevant for the GPU, unraid, browser and email
  questions.
- Server restarted on the new config (pid 94959). Vector cache now 100%
  `embeddinggemma`.

## Notes / open

- True keyword hits still lead the ranking. A meaning-only match (no shared
  words) scores `2 * cosine`, which is up to ~1.2, while entries with one or
  more keyword matches score 1.0 or higher. This was the same with nomic. Recheck
  `SEMANTIC_WEIGHT` if you want meaning-only hits to rank higher.
- `agentctl.py restart` can fail with "another server holds server.pid": the
  stop step returns when HTTP closes, but the old process can still hold the
  flock for a few seconds. Wait a few seconds and run `agentctl.py start`
  again, or stop and wait for the process to exit before start.
- Startup catch-up runs again on every server start and can rewrite entries;
  the vector cache is refreshed after those writes.
