# Compaction logging: timestamps and verbose detail

Date: 2026-12-12 08:47

**Status:** implemented and committed (`2f74ebe` — `miniagent/log.py` plus the compaction fixes).

## Why

The chat showed no compaction message and `server.log` had no line to check
against. The startup lines had no time, and a turn that compacted nothing and a
turn whose notice never arrived looked the same. Two questions had no answer in
the log: "did compaction run?" and "if not, why?".

## What changed

**New `miniagent/log.py`.** `log(message, verbose=False)` writes one line to
stdout with a `YYYY-MM-DD HH:MM:SS` prefix and flushes it. Lines marked
`verbose=True` are written only when the server runs with `--verbose`, which is
now passed to `set_verbose()` at startup. `agentctl.py restart --verbose` turns
it on; the flag already existed for request logging.

**`Session._maybe_compact`** now logs every turn, so the log answers "did it
compact?" without a flag:

| line | when |
| --- | --- |
| `compaction: bin not needed (5,161 of 13,107 tokens, 39% of 16,384)` | the context is under the trigger |
| `compaction: bin starting (N tokens, trigger T of L)` | it is over the trigger, before the summary call |
| `compaction: bin skipped — only the kept tail is in the window (...)` | no turn boundary to cut at |
| `compaction: bin failed after 1.2s: ...` | the summary call raised |
| `compacted: ... (segment N)` | the summary was applied (unchanged text, now stamped) |
| `compaction: bin done in 1.2s — window A -> B messages, X -> Y tokens; cut at ...` | verbose only, the numbers behind the line above |
| `compaction: bin off (no context budget)` | verbose only, a chat with no compactor |

The record size is printed next to the window size on the verbose line, so a
line that looks like a shrink can be seen to keep every message.

**`server.py`** stamps the two compaction startup lines (`context: <chat> ...
compacting at ...`) and hands `--verbose` to the log module. Request logging
keeps its old behaviour.

## Tests

`python3 scratch/server_repro.py` (stub model, `--context-tokens 1500`,
`--verbose`) still shows transcripts 2 → 4 → 6 → 8 → 10 that never shrink, and
now prints the stamped lines above, including a real `compacted:` with its
verbose `done` line. `compileall` passes.

The rig was updated: it matched log lines with `startswith`, which a timestamp
prefix breaks; it now matches the message text.
