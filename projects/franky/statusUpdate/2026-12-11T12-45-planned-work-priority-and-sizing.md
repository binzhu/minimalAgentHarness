> **Superseded (2026-12-13):** this planning list now lives in `projects/franky/projectTracker.md` (Open work + Decisions). Kept as the historical record.

# Planned work — priority order, sizing, and dependencies

Date: 2026-12-11 (Fri)
Companion to: `2026-12-11T12-30-memory-knowledge-pipeline-design.md` (item 8's
design) and `2026-12-11T05-34-compaction-archive-and-scrollback-design.md`
(the archive system, implemented in `miniagent/archive.py`).

The eight planned items, ordered by priority with estimated size and external
dependencies. Code facts verified against the current tree: multi-chat
scaffolding partly exists (`server.py` has `self.server.chats`, transcripts are
per-chat-id — `bin.json`, `default.json`), and PWA infra exists (`sw.js`,
`manifest.webmanifest`, icons are in the static asset allowlist).

## Analysis table

| # | Item | Priority | Est. LOC | External deps | Notes |
|---|------|----------|----------|---------------|-------|
| 6 | Persist text input across reload | ✅ shipped (`d9cd2f7`) | 15–25 | None | `localStorage` on input, clear on accepted turn |
| 2 | Server reload button | ✅ shipped (`d9cd2f7`) | 60–100 | None | UI button → `POST /reload` → graceful restart; `begin_shutdown` + pid file exist. Risk: self-terminating server needs a supervisor or re-exec trick |
| 3 | Todo + shopping list | 3 — user value | 250–400 | None | Tools (`todo_add/list/done`) + JSONL store (archive pattern) + on-demand chat rendering |
| 1 | Sandbox / limited workspace | 4 — foundation | 300–600 | Maybe: `bwrap` (usually preinstalled on Fedora) or Landlock (kernel, no package); Docker for stronger isolation | Scope is "run everything, limited workspace", much cheaper than full sandboxing: `bwrap --bind` or path-resolve under workspace + Landlock deny. Gates the safety story for 4, 8's search tool, and `run_terminal` |
| 8 | Knowledge distillation (phase 1) | 5 — after/parallel to 1 | 300–450 | None (reuses existing provider) | `knowledge.py` + distil hook + `search_knowledge`. The search tool wants sandbox in place; the distil hook doesn't — can start immediately |
| 4 | Gmail read + poll | 6 — has deps | 350–500 | Yes: `google-api-python-client`, `google-auth-oauthlib` (pip); OAuth consent is a manual browser step | Token storage per user under `memory/<user>/`, history-ID polling, ICS parsing (`icalendar` optional). Feeds item 5 |
| 5 | Reminders + PWA notifications | 7 — builds on 4/cron | 250–400 | Yes for push: `pywebpush` + VAPID keys (pip); in-page `Notification` API is dep-free | Two tiers: (a) in-page notification when tab open — trivial; (b) true push when closed — needs VAPID + delivery endpoint on top of cron. Do (a) with cron reminders, (b) later |
| 7 | Multi-chat sessions | 8 — biggest | 500–900 | None | Server side half-exists (per-chat transcripts, `chats.busy()`). The work is UI (chat switcher, per-chat views) + routing + auth scoping. Last: it multiplies the surface of everything else |
| 9 | Unified configuration file | 5 — consolidation | 300–450 | None (tiny JSONC parser optional, ~50 LOC) | One `config.json` for server/provider/search/browser/google/gmail knobs, Nextcloud/Minecraft style. Wrinkles found in the tree: `websearch/config.json` is JSONC (has `//` comments), `local.json` holds live secrets, `browser_max_steps` already overlaps `browseruse/config.json`. Prompts and `tools.json` stay separate (content, not knobs). Breaking change to all loaders — needs a migration that preserves secrets |
| 9b | Config UI page | 5b — with item 9 | 150–250 | None | `GET /config` (secrets redacted) + `PUT /config` (validate → atomic write). Cheap *because* item 9 unifies the formats; `config.py`'s validation is the hard part and already exists. Design points: redact secrets on read, never echo them on write (sentinel or omit), drop comments in the unified file (UI rewrites destroy them), mark restart-required vs live-reload knobs, "save + restart" reuses item 2's `/reload`. Auth: operator-only, behind existing Google sign-in |
| 10 | Proactive memory writing | 5c — after 8 phase 1 | 150–300 | None (reuses knowledge store) | Agent-initiated `knowledge_write` tool + end-of-turn distil trigger, so facts are persisted during the conversation instead of only at compaction (Muse pattern). Depends on item 8's knowledge store and entry shape; the tool itself is small — the trigger policy is the design work |
| 12 | `coding_agent` sub-agent | ✅ shipped (`ffa0b56`) | 150–250 | None (v1); item 1 sandbox makes v2 safe | Main agent plans, sub-agent executes: separate Agent with its own prompt/budget/toolbox, returns only a summary — code context stays out of chat and chat context stays out of the code work. Mirrors the `browser_use` wiring. Design: `2026-12-12T15-30-coding-subagent-design.md` |
| 11 | Streaming scroll anchor + "↓ latest" pill | ✅ shipped (`002772e`, `bf62e72`) | 30–50 | None | During streaming, an upward scroll gesture switches the turn to anchored mode (response top stays in view, no auto-scroll for the rest of the turn) plus a "↓ latest" pill to jump back to the tail. Replaces the nearBottom() 120px snap that loses the race against the stream. Design + implementation sketch: `2026-12-12T11-32-streaming-scroll-anchor-plan.md` |

Total for everything: roughly **2,630–4,300 LOC** — about 3–4 weeks of focused
evenings, with Batch A delivering same-day relief.

## Dependency order

```
6 ─┐
2 ─┤ (independent quick wins, do anytime)
   │
3 ─┼─ independent, pure user value
   │
1 ─┴─→ 8 (search tool wants sandbox) ─→ 7 (knowledge layout already per-chat)
4 ────→ 5 (gmail events become reminder sources; cron exists)
```

Key interactions:

* **8 does not block on 1** for distillation (write path) — only
  `search_knowledge` (read path) wants the sandbox. The two can be split.
* **4 feeds 5**: "important date from email" → reminder → PWA notification is
  the natural pipeline. Building 4 first makes 5's reminder sources richer
  than manual-only.
* **7 and 8**: multi-chat affects knowledge distillation, but the design
  already anticipated it — knowledge lives under `memory/<chat id>/knowledge/`,
  so per-chat distillation works unchanged when multi-chat lands. The only new
  question is *shared* knowledge (the "RX 6800" fact is not chat-specific):
  that is the `shared` chat id extension, phase 2, and multi-chat makes it
  worth doing.

* **9 before 1, 4, 8**: sandbox, gmail, and knowledge-distillation all add
  configuration knobs. Consolidating first means each lands in the unified
  file instead of spreading across `local.json`, a new `gmail.json`, and
  engine blocks. The gmail item's token storage and the sandbox's workspace
  path are the two knobs most likely to be added soonest.

## Suggested batches

* **Batch A (same weekend, ~180–200 LOC, zero deps):** items 6 + 2 + 11. All
  three are UX irritants hit daily.
* **Batch B (user value, no deps):** item 3.
* **Batch B2 (consolidation + UI, no deps):** items 9 + 9b together — the
  config page is only ~150–250 LOC extra on top of the consolidation, and
  building them together means the schema is designed for editability (typed
  fields, descriptions, restart-required flags) instead of retrofitting. Do
  this before C/D/E so their new knobs land in one file *and* one page.
* **Batch C (the big rock):** item 1 sandbox — decide bwrap vs Landlock first;
  that choice sets the ceiling.
* **Batch D:** item 8 phase 1 (distil hook can start during C) → item 4 →
  item 5a. Item 10 (proactive memory writing) follows item 8 phase 1 —
  it reuses the knowledge store and adds an agent-facing write tool +
  end-of-turn trigger.
* **Batch E:** items 7, then 8's shared-knowledge extension, then 5b (true
  push).

## Status

Batch A is complete: items 6 and 2 shipped in `d9cd2f7` (input draft
persistence + `/restart` command and UI), items 11 and 12 shipped 2026-12-12
(scroll anchor `002772e`/`bf62e72`, coding sub-agent `ffa0b56`). **Next up, in
priority order: item 3 (todo + shopping list), then item 1 (sandbox)** — the
sandbox gates 4, 8's search tool, and upgrades `coding_agent` to v2. Items 9/9b
(unified config + config page) remain the recommended consolidation before C/D/E.

(Items 11 and 12 added 2026-12-12; both are shipped.)

---

## Pinned to item 1 (sandbox): the self-editing pipeline

Pinned here because the sandbox is what makes it necessary — once the agent is
 confined to a workspace, direct file-write to live code goes away, and this is
 the design that gives the editing capability back in a governed, roundabout
 way. (Companion to the sandbox row above; not a separate numbered item.)

### The shape

```
sandbox workspace (clone of repo)
   → agent writes code + tests, runs them
   → push to agent branch, open PR
   → merge skill: checks tests passed [+ policy gates]
   → main updated
   → reload button (item 2) = the "apply to live" step
```

Two natural human checkpoints fall out: **approve the merge**, and **trigger
the reload**. Merging updates the source of truth; reload is what actually
runs it. That separation is clean.

### Why PR + gated merge beats direct file-write

Direct edit today has no audit, no test gate, no review, and instant breakage
risk. The pipeline inserts three things direct-write lacks:

1. **Audit trail** — every self-change is a commit with a diff, attributable
   and revertable.
2. **Test gate** — the change must be proven working in the sandbox before it
   can touch main.
3. **Reversibility** — a bad merge is a `git revert` + reload, not a corrupted
   live file.

The workflow already exists in this repo (the `freebuff-memory` branch →
fast-forward merge to main); the pipeline formalizes an emerging pattern.

### The sharp edge: the bootstrap problem

The merge skill *is* the security model. If the agent can merge to main
unconditionally, the sandbox is theater — it writes anything and self-approves.
All the value lives in **what conditions the merge skill enforces**, and the
deepest version is:

> **The agent can change its own behavior, but not the rules about changing
> its own behavior, without human sign-off.**

If the agent can edit the merge-skill's *policy* (protected paths, approval
requirements), the gate is only as strong as the agent's current honesty — and
the agent is the thing being gated. This is the curious-George problem, and it
needs deliberate design, not just "add a skill."

**Defuse it by putting the merge policy outside the agent's editable surface:**

* The policy (protected paths, approval requirements) lives in a config file or
  protected directory that agent PRs **cannot touch** without human-signed
  approval — a constitution layer.
* Concretely: the agent cannot open a PR that modifies the server's auth, the
  merge policy itself, or secret-handling code. Those require the human to
  approve the diff directly.
* Everything else — features, fixes, tests, docs — flows through the normal
  PR → merge path. The constitution is small and immutable-by-the-agent; the
  rest is autonomous.

### What it needs concretely

| Piece | Note |
|---|---|
| **Scoped deploy key** | Write access to *this repo only*, not admin, not other repos. Lives in the workspace, never the host config |
| **Merge policy file** | The constitution — protected paths + approval rules. Human-edited, agent-PR-blocked |
| **Test gate** | Merge skill refuses unless tests pass (CI status or in-sandbox run) |
| **Reload as apply** | Reuses item 2's `/reload` — merge ≠ running |
| **Revert path** | Merge skill can also revert a bad merge |

### Honest caveat

This design gives the agent the *capability* to self-modify with governance,
but it does not change the underlying fact that the agent writes the code that
governs it. The constitution layer is a strong boundary, not a perfect one — a
sufficiently motivated future version could argue around a policy. That is not
a flaw in the design; it is inherent to self-modifying systems, and the
mitigation is exactly the human-in-the-loop: **a human reviews the diffs and
holds the merge/reload keys.** The design's job is to make every self-change
visible and reversible so that human review is meaningful. This design does
that well.
