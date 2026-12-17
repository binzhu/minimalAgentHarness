> **Design only — tracked in `projects/franky/projectTracker.md`** (Open work). No code written; kept as the design reference.

# Knowledge vector cache in memory: read the file only when it changes

Date: 2026-12-16
Status: design only — no code written. For review before implementation.

## The problem

`VectorStore.ensure()` (`miniagent/knowledge/vectors.py`) reads and parses the
whole `vectors.jsonl` on every knowledge search and every injection. The
search then compares the query to every vector with `cosine()` in pure Python,
which computes a dot product and two square roots per pair.

At the current size (423 entries, 3.3 MB) this is fine. It does not stay fine:
two adults adding a few facts a day reach thousands of entries in a few years.
At 20,000 entries the file read is tens of megabytes per query, and the scan
takes about 2 seconds per query.

The vectors never change for the same text and model. The file is a derived
cache. Reading it again per query is wasted work.

## Goal

- Keep the parsed vectors in memory for the life of the process.
- Re-read the file only when it has changed on disk.
- Keep the public API of `VectorStore` (`ensure`, `similarities`) unchanged.
- No new dependency.

## Non-goals

- numpy or a vector database. That is a later step if the store reaches
  millions of entries (see "Open questions").
- Pruning inactive entries. Separate work.

## Design

All changes stay inside `miniagent/knowledge/vectors.py`. Nothing above it
changes.

### 1. One cache entry per file

Add a module-level cache next to the existing `_LOCKS`:

```
_CACHE: dict[str, list[dict]]     # resolved path -> parsed records
_STAMPS: dict[str, tuple[int, int]]  # resolved path -> (mtime_ns, size)
```

The lock already exists per path (`_lock_for`). Use it for cache reads and
writes too.

### 2. `_read()` checks the file stamp first

- `stat()` the file. Get `st_mtime_ns` and `st_size`.
- If the stamp matches, return the cached list. No file read, no JSON parse.
- If the file is missing, drop the cache entry and return `[]`.
- If the stamp differs, read and parse as today, store the list and the new
  stamp, return it.

This also catches external writers: the `embed` and `backfill` CLI commands
and any other process that replaces the file change the stamp.

### 3. `_write()` refreshes the cache

After the atomic replace, store the new record list and the new file stamp, so
the next search does not re-read the file it just wrote.

### 4. Normalize once

When records enter the cache, compute each vector's length once and keep a
unit-length copy (divide each value by the length). Then similarity in
`similarities()` is a plain dot product, with no `sqrt` per pair. The stored
JSON stays unchanged; the file keeps the rounded vectors as they are today.

Result must match the old `cosine()` within 1e-6 on the same inputs.

### 5. Memory footprint

A cached vector as a Python list of 768 floats uses about 25 KB. 20,000
entries would then use about 500 MB. To avoid that, the cache keeps only the
normalized vectors in compact `array("f")` storage (about 3 KB per vector,
about 60 MB at 20,000 entries). The parsed records from the file are kept
too, as they are today.

### 6. Optional config lever

`knowledge.embed.memory_cache` (default `true`). When `false`, every call
reads the file as today. This is useful for a test or to compare timings.
No other setting changes.

## What does not change

- `vectors.jsonl` layout: `{id, hash, model, vector}` per line.
- Stale-text and model checks in `ensure()`.
- Keyword fallback on any embed failure.
- Callers: `knowledge/service.py`, `prompt.py`, tools.

## Tests

Add to `tests/miniagent/knowledge/test_knowledge.py`:

1. Second `ensure()` call on the same file does not invoke `_read` again
   (patch or count the file open).
2. An external rewrite of `vectors.jsonl` is picked up by the next call.
3. `_write()` followed by `similarities()` sees the new vector.
4. Normalized dot product equals `cosine()` within tolerance on sample
   vectors.
5. Missing file still returns `{}` / `[]` with no cached stale data.

## Verification

- `py_compile` over `vectors.py`.
- `tests.miniagent.knowledge.test_knowledge` passes.
- Timing check on real data for `binzhu`: search before and after the change
  at the current 423 entries, and on a synthetic 20,000-entry file. Report
  both numbers.

## Open questions

- Switch similarity to numpy only after a benchmark shows pure Python is too
  slow at the expected size. numpy adds a dependency to a project that has
  kept dependencies minimal.
- When to move to a vector database or Neo4j: when many users or millions of
  entries exist. Not now.
