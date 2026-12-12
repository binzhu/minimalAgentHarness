# Design: `coding_agent` — a coding sub-agent, isolated from chat context

Date: 2026-12-12 (Sat)
Companion to: `2026-12-11T12-45-planned-work-priority-and-sizing.md`
(item 1, the sandbox) and the self-editing pipeline section of that doc.
Registered there as item 12.

## The idea

The main agent (chat) plans; a coding sub-agent executes. The main agent
reads code, designs, writes the plan, and specifies acceptance criteria; the
sub-agent applies edits, runs tests, iterates on failures, and hands back
results. The two contexts never mix — which is the whole point:

* **Code context stays out of chat.** A change that touches eight files and
  runs four test suites would flood the conversation with file dumps and test
  output. None of that enters chat; only the summary does.
* **Chat context stays out of the code work.** The sub-agent gets a clean
  context: task spec + plan file. It cannot inherit the conversation's
  assumptions, half-decided tradeoffs, or drifted conclusions — it works
  only from what was written down and approved.

## The precedent already in the tree

`browser_use` (`miniagent/tools.py` `_browser_tool()`, ~line 239) is exactly
this pattern:

* builds a **separate `Agent`** with its own system prompt
  (`config/browser_prompt.md`), own step budget, own provider instance;
* reports progress on `box.on_event` — the same channel the main loop uses,
  so the web UI shows sub-agent activity live;
* returns **only a summary** to the main agent; the sub-agent's full
  transcript is thrown away (context hygiene);
* degrades gracefully — missing config means the tool schema is not offered.

`coding_agent` is the same wiring with a different prompt, workspace policy,
and tool list.

## Design

### Tool shape

`coding_agent(task: str, plan_path: str | None = None) -> str`

* `task` — what to change, where, and what "done" means (tests to pass).
* `plan_path` — the main agent's plan, written to a file before the call.
  The plan file is the *entire* shared context: approved decisions in, chat
  noise out. The sub-agent reads it first and works to it, rather than
  re-deriving decisions and drifting from what was approved.

### Its toolbox

`list_dir`, `read_file`, `write_file`, `run_python`,
`run_terminal_command` — full edit-and-test hands, but:

* **no `browser_use`** — no sub-sub-agents;
* **no `web_search`** initially — can be added later behind the same
  "missing piece skips the schema" rule as the browser tool;
* **no `coding_agent`** — recursion is a budget hole.

### Output contract

The summary returned to chat states: files changed, commands run, test
results, open issues. The main agent reviews and decides next steps. The
sub-agent does **not** commit or push — that stays human-gated, per the
self-editing pipeline design (approve the merge, trigger the reload).

### Budget

`server.coding_max_steps` in `config/local.json` (mirrors
`browser_max_steps`; default ~100 — edits plus test runs eat steps fast).
Validated in `config.py` like its siblings.

### Prompt

`config/coding_prompt.md`: read before you write; run the tests before
claiming done; report what you ran and what passed; leave the tree in a
state the tests accept; do not commit.

## Sandbox interaction

The sandbox (item 1) is *nice* for this tool but not a prerequisite. Two
versions:

* **v1, no sandbox:** run tests in a temp dir / throwaway runtime (the
  scratch-rig pattern); edits are diff-reviewed by the human before landing.
  Nothing reaches `main` without review.
* **v2, with sandbox:** point the sub-agent's workspace at the sandbox clone
  and it can thrash safely — a config change, not a redesign. The pipeline
  then closes: sub-agent edits the clone → PR → gated merge → reload.

Shipping v1 first means item 12 is not blocked on the big sandbox rock, and
v1's diff-review habit is exactly what v2 needs anyway.

## Sizing

~150–250 LOC:

| Piece | LOC |
|---|---|
| Tool factory in `tools.py` (mirrors `_browser_tool`) | ~80 |
| `config/coding_prompt.md` | ~40 |
| Config key + validation (`config.py`, sample, README) | ~30 |
| Event/UI surfacing (reuse `on_event` path) | ~40 |
| Test rig (fake provider, like `scratch/step_limit_repro.py`) | ~60 |

## Open questions

* Where does the plan file live? `scratch/plans/` vs the workspace root vs
  under the runtime dir. Leaning `scratch/plans/<timestamp>-<slug>.md` —
  already gitignored, already the convention for rigs and notes.
* Should the sub-agent get `run_terminal_command` unconfined in v1, or only
  test commands? Unconfined is simpler; the sandbox will confine it later.
* Multi-file changes: one `coding_agent` call per plan step, or one call for
  the whole plan? Leaning whole-plan — the sub-agent's own step budget is
  the throttle.

## Status

**Implemented and committed 2026-12-12** (`ffa0b56`; v1, no sandbox — diff-reviewed as designed).
`scratch/coding_agent_repro.py` verifies the full path through a real
`build_toolbox`: schema from `config/tools.json`, plan file reaches the
sub-agent, coding prompt is its system prompt, forbidden hands
(browser/search/recursion) are not offered, only the report returns,
progress events flow on the `coding` channel, and a provider crash becomes
an ERROR string instead of a crash.

Open questions resolved during implementation:

* Plan file location: caller's choice via `plan_path`, resolved inside the
  workspace (`box._resolve`). The rig uses `workspace/plan.md`.
* `run_terminal_command` is unconfined in v1, as predicted; the sandbox
  (item 1) will confine it later.
* Whole-plan per call, one call per plan — the sub-agent's step budget is
  the throttle.

Deviations from the sketch: the `coding` progress events reuse the browser
sub-agent's forwarding shape (tool activity + stop only, on a separate
channel) but the web page does not draw them yet — same as `browser` events
today, so parity, not regression. Drawing them is a small follow-up.