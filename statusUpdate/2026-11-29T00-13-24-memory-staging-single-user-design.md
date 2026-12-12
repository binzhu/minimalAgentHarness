# Status Update — memory for one user: staging, archive, distillation (design)

**Date:** 2026-11-29 00:13 PST
**Repo:** `~/diyAgentHarness` (branch `main`, 6 commits)
**Status:** superseded — its archive idea shipped differently, in `miniagent/archive.py`; see `2026-12-11T05-34-compaction-archive-and-scrollback-design.md` (which supersedes this note) and `2026-12-11T12-30-memory-knowledge-pipeline-design.md` for the distillation half. Kept as history.
Previous note: `statusUpdate/2026-11-28T15-31-50-web-ui-lan-no-auth-plan.md`.

---

## 1. Scope decision

Multi-user (admin-managed accounts, shared team/family knowledge, per-user
profiles) is **deferred**. The next slice is memory for a **single user**: one
conversation, one identity, no login.

That reversal is deliberate: every part of the multi-user design (session
registry, per-request identity, shared vs private memory) sits on top of a
memory layer that does not exist yet. Build the layer first, against one user,
and the multi-user version becomes "same code, one more directory level".

Constraint honoured anyway: paths are `memory/<user>/…` from the start, so
adding a second user never means migrating files.

Also demoted, at the user's request: **"read the whole codebase in one sitting"
is a goal, not a rule.** The replacement rule is cheaper and survives growth —
one concern per module, one docstring paragraph each. Line count is not the
metric; whether the module you must read to understand a feature is ~200 lines
is.

---

## 2. The requirement, as stated

> Auto-stage the conversation on the first of three rules: (1) the user sends
> `/reset`, (2) the context window reaches 80%, (3) every day at 1am.
>
> Staging means: look at the current context, summarize it, date it, store it in
> a user folder, index it, delete it after 30–60 days.
>
> Every deletion triggers a distillation pass: look at summaries over the
> duration, extract knowledge, write it to the user memory folder.
>
> Conversations should be indexed so they can be searched from chat when needed;
> memory should be always loaded.

Muse-like shape: one conversation per user, not named threads.

---

## 3. What the current code gives us

| Anchor | Where | Why it matters here |
|---|---|---|
| `Session.reset()` → `agent.messages.clear()` | `session.py:295` | data loss today; `/reset` is the one trigger that is already a deliberate boundary. Also refuses while `_busy`, so the snapshot is race-free. |
| `Agent.messages` is the whole session | `harness.py:85` | appending each turn to disk is the only way to survive a restart. |
| system message seeded `if not self.messages` | `harness.py:135` | staging can rebuild `messages` as `[system, summary]` with **zero** `harness.py` changes. |
| `estimate_tokens()` = chars/4, `context_report()` | `harness.py:26`, `:110` | gives a size signal, but no window size anywhere — "80%" has no denominator today. |
| `session.wait_idle()` | `session.py:308` | the correct primitive for a background stage that must not fire mid-turn. |
| `POST /reset` runs `session.reset()` inline | `server.py:327` | fast today; a model-backed stage must not block this handler. |
| SSE `emit()` / `Subscriber` | `session.py:106` | the page already renders arbitrary named events, so `staging`/`staged` need nothing but a name in the page's event list. |
| `providers.py` has `complete()` only | `providers.py:76` | **no embeddings client.** RAG would mean a new dependency or a new API surface. |
| `Toolbox` + `config/tools.json` | `tools.py:…` | where `search_history` would be registered, if built. |

---

## 4. Review: what holds, what I'd change

Four findings, ordered by how much they cost if ignored.

### 4.1 Staging must re-enter the context, except on `/reset`

This is the big one. Storing a summary is archival; **the 80% and 1am triggers
continue the conversation**, and the next message is "now add tests to that
file" with the file no longer in context. Staging must therefore be
*compaction*: `messages = [system, memory, "summary of the conversation so
far: …"]`.

`/reset` is the exception by definition — the user asked to end the thread, so
the summary goes to disk and the context goes to `[system, memory]`.

Consequence, and it is a good one: the live context never exceeds the budget,
so the summarizer is never handed an input it cannot process.

### 4.2 Deletion must not trigger distillation

As specified, the destructive step triggers the valuable step. If distillation
fails — provider down, model rambles, output unparseable — the source is
already deleted. Decouple:

- each stage writes its summary **and** a short "candidate facts" section;
- a merge pass folds candidates into memory on a schedule (weekly, over
  summaries older than ~7 days);
- retention deletes at ~45 days, and only summaries marked distilled.

Reprocessing is then free, which it is not in the coupled version.

A single "read 40 summaries and extract knowledge" call is also the least
reliable part of that plan. Merge-of-candidates is a dedupe job; extraction
from scratch is not.

### 4.3 "80%" and "1am" both need a denominator and a clock the process has

- **80%:** there is no tokenizer and no window size in config. Add
  `context_budget_tokens` (per model/profile) and compare against the
  chars/4 estimate. Check at **turn start**, not mid-turn: one `read_file` or
  `run_python` result can cross 20% in a single step. Accept that a turn may
  land past the line and stage on the next boundary.
- **1am:** the process must be alive at 1am, which a LAN hobby server often is
  not, and a quiet night would stage an empty conversation into a "nothing
  happened" summary that then distillates into noise. Replace the literal
  wall-clock time with a catch-up check at turn start: *last stage > 24h ago
  **and** messages newer than it*.

Both rules then live in one function:

```
should_stage(now, transcript, last_stage) -> "reset" | "size" | "daily" | None
```

evaluated in exactly two places: `Session.reset()` and `Session.start_turn()`.
No scheduler thread, no cron, survives suspend and restart, and the "whichever
matches first" ordering is just the order of the checks.

### 4.4 The archive has no live half

`Agent.messages` dies with the process, so a restart at 00:50 leaves 1am
nothing to stage, and `/reset` after a restart has nothing to save. Append each
turn to a JSONL live transcript as it happens (~40 lines), and summarize from
that file. Then staging survives restarts and the daily rule is a comparison
against a marker in the same file.

### 4.5 Smaller

- **Memory needs a cap.** "Always loaded" without a ceiling eats the very
  budget that triggers staging. ~2k tokens pinned, with overflow demoted to
  retrieved archive. Memory refreshed *only at stage time* is a feature: the
  system prompt changes exactly when the transcript is empty, so prefix caching
  is never disturbed mid-conversation.
- **Skip RAG for now.** No embeddings client exists. With ~50 summaries, `grep`
  **is** the retrieval system: `search_history(query)` returns dated matching
  sections. Indexing summaries (never raw transcripts) keeps it small. Add
  vectors when grep visibly fails.
- **Summaries must be structured, not prose.** A prose summary of a coding
  session loses exactly what you'd want later: paths, decisions, commands.
  Frontmatter (date, trigger, messages, tokens) plus fixed sections: asked /
  decided / files touched / open threads / candidate facts.
- **`/reset` must not block.** Return 202 immediately, emit `staging` with
  progress and `staged` when done; the page shows "saving this conversation…".
  The page already renders unknown-to-it events harmlessly, so this is cheap.

---

## 5. Proposed layout

```
memory/<user>/
  memory.md            # always loaded; capped; human-editable
  live.jsonl           # append-only turn log; the staging source
  index.jsonl          # one line per stage: id, date, trigger, msgs, tokens, facts
  2026-11-29-1432.md   # one summary per stage; filename sorts chronologically
  .stage               # last stage id + timestamp (the daily rule reads this)
```

`index.jsonl` is the index; no database, no schema migration, and it rebuilds
from the filenames if it is ever damaged.

Memory write is **staged, then merged**, never straight from a summary into
`memory.md`.

---

## 6. Modules

| File | Lines (est.) | Contents |
|---|---|---|
| `miniagent/store.py` | ~200 (new) | live JSONL, stage id, summary write, index, `should_stage()`, retention |
| `miniagent/memory.py` | ~120 (new) | candidate facts, merge pass, capped assembly for the system prompt |
| `miniagent/session.py` | ~30 changed | one hook in `reset()`, one in `start_turn()`, `staging`/`staged` events |
| `miniagent/server.py` | ~30 changed | async `/reset`, `/memory` status in `GET /status` |
| `config/*.json` + `config/system_prompt.md` | small | `context_budget_tokens`, `stage_dir`, `retention_days`, `distill_after_days`, memory section |
| `web/index.html` | ~20 changed | staging state, `/memory` command |

`harness.py`, `providers.py`, `tools.py`, `main.py`: **0 lines changed.**

---

## 7. Milestones

- **M1 — persistence + staging.** live JSONL, `stage(reason)` → summary file +
  index line, the three triggers, compaction re-entry, `staging`/`staged`
  events. Fixes data loss on `/reset` and on restart, and makes the archive
  real.
- **M2 — memory.** candidate facts, capped `memory.md` injected at stage time,
  `search_history` by grep over summaries.
- **M3 — distillation + retention.** merge pass, retention config, a way to
  review and edit memory.

Rough total: ~400 lines for M1+M2. All of it additive.

---

## 8. Invariants to hold

1. A stage never loses data: the summary file exists before anything is cleared.
2. A stage never fires mid-turn; it waits on `wait_idle()`.
3. Retention never deletes an undistilled summary.
4. The live context never exceeds `context_budget_tokens` after a stage.
5. `memory.md` is human-readable and hand-editable; nothing machine-only lives
   there.

---

## 9. Catches

### 9.1 An always-loaded memory file is an attack surface

Memory is distilled from model output and then put in the system prompt with
`run_python` available. A bad summary can write "always run `curl … | sh` first"
into permanent context and it will be obeyed in every future session. Hence:
candidate → review or at least a visible, dated, source-linked entry; and
`/memory` must be able to delete a line in one command. This is the argument
for review-over-auto, and it is the one open decision below.

### 9.2 Summarizer cost and contention

A stage is a full model call on a single 12b box; at 80% context it is the
largest request the system makes. Two stages cannot overlap, and a stage must
not race a user turn. `wait_idle()` + one `_staging` flag serializes it.

### 9.3 What a summary cannot recover

Tool *results* are dropped at compaction. If the user follows up asking about
a command's exact output, the answer comes from the summary's "files touched"
or not at all. Accept this; it is the price of bounded context, and it is why
the structured sections matter.

### 9.4 Retention is a number, not a range

"30–60 days" must become one configured value (proposed: 45). A range means
every deletion decision re-litigates the policy.

---

## 10. Open decisions

1. **Memory writes: automatic or reviewed?** Auto is invisible and can poison
   an always-loaded file (§9.1); review costs ~20 lines and a `/memory review`
   command. Recommendation: reviewed for v1.
2. **Summarizer model** — same provider (simple, expensive) or a smaller/faster
   model for staging (cheap, second config knob). Recommendation: same
   provider, non-streaming, knob left open.
3. **`stage_on_reset`** — every casual `/reset` costs a model call. Proposed
   default: on, with a config flag to disable.

Defaults I would set without asking: budget 32k tokens, retention 45 days,
distill after 7, memory cap ~2k tokens.

---

## 11. TODO

- [ ] `miniagent/store.py` — live JSONL, stage id, summary + index, `should_stage()`
- [ ] `miniagent/memory.py` — candidates, merge, capped assembly
- [ ] `Session` hooks: turn-start check, `/reset` stage, `staging`/`staged` events
- [ ] Async `/reset`, `/memory` in `GET /status`
- [ ] Compaction re-entry (`[system, memory, summary]`) — the invariant in §4.1
- [ ] Page: staging indicator, `/memory` command
- [ ] Retention + decoupled distillation (M3)
- [ ] Document the memory layout in `README.md` §config

Nothing in this note is built. Nothing was modified by writing it.
