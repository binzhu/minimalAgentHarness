# Working agreement — git policy

Date: 2026-12-12 (Sat)

## Rule (refined 2026-12-12, same day)

- **Division of labor:** doc updates are done directly by the main agent;
  code changes are handed to the `coding_agent` sub-agent, which edits and
  tests in the working tree and reports back.
- **Commit:** both the main agent and the coding sub-agent may commit
  completed, verified work.
- **Push:** neither pushes without an explicit human go-ahead. "Push" from
  the operator is the trigger; until then, commits stay local.
- The rule is recorded in `config/system_prompt.md` (the live prompt) so it
  governs every session, not just this one.

## Why

The operator reviews before code leaves the machine. Committing keeps history
clean and reviewable; pushing is the point of no return, so it stays gated.

## Status

Agreed 2026-12-12 after the doc-cleanup push; refined the same day to allow
the coding sub-agent to commit (it still never pushes) and to record the
doc-vs-code division of labor. Recorded in `config/system_prompt.md`.

Note: `config/system_prompt.md` is gitignored (one deployment's persona), so
this rule lives in the live prompt on this machine plus this note for the
record; `config/sample.system_prompt.md` is the committed template and is
deliberately persona-free, so it does not carry household-specific policy.