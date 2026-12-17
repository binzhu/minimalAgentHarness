# Per-user tool boundary: path jail and bwrap sandbox

**Date:** 2026-12-16 21:45 PST

## What changed

- Normal signed-in users (`admin` not true) get a limited tool scope:
  `users/<id>/documents/`, `pages/`, `uploads/` and `scratch/`.
- File tools (`list_dir`, `read_file`, `write_file`, `read_document`,
  `pdf_fill`, and sub-agent copies) refuse paths outside those folders,
  including symlink escapes.
- `run_python` and `run_terminal_command` for a normal user run through
  Bubblewrap (`bwrap`): separate namespaces, no network, only the user's four
  folders visible under the workspace path, `/tmp` private.
- If `bwrap` is missing, shell and Python fail for a normal user. There is no
  unsandboxed fallback.
- Admin users and the operator keep the whole workspace, as before.
- Cron jobs and weekly knowledge verify now build a per-owner toolbox, so a
  normal user's background job/verify runs with the same scope and sandbox.
- `gmail_latency` for a normal user reads only their own worklogs.
- `write_file` reports the repo-relative path with a leading slash
  (`/users/<id>/documents/...`), and path tools accept that leading-slash form,
  so chat links open the file viewer and edit still works for `.md` and `.txt`.
- No new config knob; scope follows the `admin` flag in `config/users.json`.

## Files

New:
- `miniagent/agent/scope.py` — user folder roots and scope application.
- `miniagent/agent/sandbox.py` — `bwrap` command builder.
- `tests/miniagent/agent/test_scope.py` — scope and sandbox tests.

Changed:
- `miniagent/agent/tools.py` — `allowed_roots` path jail, sandboxed commands,
  leading-slash path support, `gmail_latency` scope, sub-agent inheritance.
- `miniagent/server/server.py` — admin helper, per-chat scope, per-user cron
  toolbox, admin callback for verify.
- `miniagent/server/cron.py` — per-job toolbox swap and restore.
- `miniagent/server/knowledge_catchup.py` — per-owner verify toolbox.
- `miniagent/server/userdata.py` — `scratch/` folder.
- `README.md`, `config/README.md` — boundary docs.

## Verification

- `python3 -m py_compile` over changed modules: pass.
- All 7 test modules: 130 tests pass, including 6 new scope/sandbox tests.
- Sandbox checked live with `bwrap`: cannot see another user's file, can write
  own folder, Python writes own scratch, no network.
