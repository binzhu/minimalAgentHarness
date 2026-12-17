# Franky project tracker

Pending work only: what is planned, unscheduled, or decided. For the current
state and the shipped record, see `projectstate.md`. Status docs under
`statusUpdate/` are the historical record — one per change, implementation
detail. When something ships or priorities change, update this file.

Last updated: 2026-12-16

## Open work

Priorities carried over from `statusUpdate/2026-12-11T12-45-planned-work-priority-and-sizing.md`
(superseded by this file), verified against the tree on 2026-12-13. None of
the open items exist in code yet.

| # | Item | Priority | Est. LOC | Deps | Design doc |
|---|---|---|---|---|---|
| 3 | Todo + shopping list (tools + JSONL store + chat rendering) | 1 — user value | 250–400 | none | planning doc |
| 1 | Sandbox / limited workspace (bwrap or Landlock) — gates safety for search tool and run_terminal | 2 — foundation | 300–600 | maybe bwrap/Landlock | planning doc |
| 9 | Unified configuration file (one config.json; migration preserving secrets) | 4 | 300–450 | none | planning doc |
| 9b | Config UI page (`GET/PUT /config`, redacted secrets) | 4b — with 9 | 150–250 | item 9 | planning doc |
| 4 | Gmail read + poll (OAuth, history-ID polling) | 5 | 350–500 | pip: google-api client; manual OAuth consent | planning doc |
| 5 | Reminders + PWA notifications (in-page tier first) | 6 — builds on 4/cron | 250–400 | pywebpush+VAPID for push tier | planning doc |
| — | Browser credential prompt (sub-agent asks human; credential never touches model) | design done, unscheduled | 150–250 | none | `statusUpdate/2026-12-13T08-55-browser-credential-prompt-design.md` |
| — | Knowledge vector cache in memory (read `vectors.jsonl` only when it changes; normalized dot product) | design done, unscheduled | 80–150 | none | `statusUpdate/2026-12-16T15-37-knowledge-vector-memory-cache-design.md` |
| — | README tree diagram: two stale root entries (`websearch/`, `browseruse/`) | trivial | 2 lines | none | — |
| — | Scratch rig imports: 10 rigs import pre-refactor module paths (local-only, gitignored) | optional | ~10 files | none | — |

## Decisions log

- **Knowledge memory is user-global:** one `users/<user>/memory/knowledge/`
  store shared across all chats; `chat_id` is provenance only, no scope field.
  Writes are automatic via a whole-chat checkpoint extractor (5-minute idle,
  startup catch-up, daily 03:00) plus the explicit `knowledge_write` tool; no
  model call runs during a turn, compaction has no separate distiller, hot tier
  auto-promotes, pruning deferred.
  (`statusUpdate/2026-12-15T19-18-memory-knowledge-distillation-design.md`,
  `statusUpdate/2026-12-15T20-45-knowledge-scheduling-shipped.md`)
- **Git policy:** commit freely, never push without an explicit human
  go-ahead. (`statusUpdate/2026-12-12T16-20-git-policy-commit-but-dont-push.md`)
- **Working agreement:** no commit after every change; iterate in the working
  tree, propose closing a commit when the tree is a cohesive feature or fix.
  (In `agents/franky/system_prompt.md`.)
- **Compaction never trims the transcript:** it only moves the model's window;
  the record keeps every message, and only `/reset` clears it.
  (`statusUpdate/2026-12-12T07-23-…`)
- **Scratch rigs are local:** `scratch/` is gitignored and untracked; the test
  suite lives on this machine only.
- **Doc paths are the sharing contract:** documents are referenced by
  repo-relative `/documents/...` or `/projects/...` paths in chat.
- **No React/Preact migration now:** a separate on-demand admin app may use
  Preact later; the chat PWA stays vanilla.