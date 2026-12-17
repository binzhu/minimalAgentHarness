# Per-user boundary verification

**Date:** 2026-12-16
**Scope:** All user-facing features, checked for per-user data separation and
feature parity. Admin (`admin: true`) and operator (bearer token) differences
are allowed.

## How this was checked

- Ran every test module: 6 modules, 124 tests, all pass.
- Ran a two-user HTTP check with temporary data. Users: `alice` (normal),
  `bob` (normal, with one side chat), `admin` (`admin: true`). I used stub chat
  sessions, so routes were real but no model call ran.
- Read the code paths for tools, background jobs, Gmail, cron and storage.

Not checked: real Google sign-in and Gmail network flows, real model tool
calls, and process restart under real traffic.

## What works

| Feature | Boundary | Result |
| --- | --- | --- |
| Sign-in and identity | Cookie names one user; bearer token is `operator`; `operator` is a reserved user id | OK |
| Chats, titles, delete | Only the signed-in user's chat list is read; another user's chat id in `?chat=` falls back to own chat; rename/delete return 404 | OK |
| Transcript, history, events, reasoning | Per chat of the signed-in user | OK |
| Uploads, images, files, document overlay | Per chat, under `users/<user>/uploads/` | OK; cross-user fetch returned 404 |
| Pages `/pages/` | Own `users/<user>/pages/` only | OK; cross-user fetch returned 404 |
| Gmail | Token, state, queue, attachments, triage records, reminders, poller and triager worklogs are per user | OK; cross-user attachment returned 404 |
| Knowledge | Store, checkpoints, catchup, verify and cleanup use the chat owner | OK |
| Dated records | `users/<user>/memory/records.db`; tools bound to the user's store | OK |
| Reminders and cron files | `users/<user>/cron/task.json` and `queue.json`; delivery to that user's main chat; push subscriptions and VAPID key per user | OK |
| Documents `/doc` | Normal user: own `documents/` only. Admin and operator: all users' `documents/` plus `projects/` | OK; reads and writes match the scope |

Admin status has one effect today: the `/doc` route scope. No other route or
tool checks `admin`.

## Gaps found

### 1. High: agent file and shell tools have no user scope

All users share one workspace: the project root (`--workspace` defaults to
`.`). `read_file`, `list_dir`, `read_document`, `write_file`, `pdf_fill`,
`run_python` and `run_terminal_command` only check that the path stays inside
that workspace.

A test with a temporary workspace confirmed that a normal user's agent tools
can:

- read and overwrite `users/<other>/documents/...`,
- read `config/server.json`, `config/users.json` and `.miniagent/server.json`
  (bearer token),
- read other users' transcripts, memory, knowledge and Gmail token files.

The system prompt tells the model to use its own folder, but nothing enforces
it. This bypasses the admin-only `/doc` boundary.

Where: `miniagent/agent/tools.py` (`Toolbox._resolve`), and
`miniagent/server/server.py` (`make_chat` passes the shared `args.workspace`).

### 2. Medium: `gmail_latency` reads across users

This tool is in every chat's tool list. It takes a `user` parameter and
defaults to all users when the parameter is empty. It returns triage run
metadata and message ids from other users' worklogs. No admin check and no
forced caller scope.

Where: `config/tools.json` (`gmail_latency`), `miniagent/agent/tools.py`,
`tools/gmail_latency/report.py`.

### 3. Medium: cron jobs lack per-user tools

The cron agent is built once at startup in `server.py`. The per-chat tools
(`gmail_search`, `gmail_attachment`, `knowledge_write`, `search_knowledge`,
`save_record`, `get_records`, `schedule_reminder`) are bound only in
`make_chat`. A cron job for a user therefore has the generic tools and the
knowledge injection block, but none of the per-user tools that the same
user's chat has.

Also `toolbox.user_id` is never set on the cron agent. If a cron job starts
the browser or coding sub-agent, that sub-agent gets no user id in its live
context.

Where: `miniagent/server/server.py` (cron agent build), `miniagent/server/cron.py`.

### 4. Medium: some worklogs are not split per user

`email_triager` and `knowledge_qa` worklogs go under
`agents/<agent>/worklog/<user>/`. `browser`, `coding_agent` and `cron`
worklogs go under `agents/<agent>/worklog/` with no user folder, so runs from
different users share one folder. The cron worklog header also has no `user`
field.

Where: `miniagent/agent/tools.py` (`write_worklog` calls for browser and
coding), `miniagent/server/cron.py` (`_worklog`).

### 5. Medium: any signed-in user can restart the server

`POST /restart` only requires a login. I confirmed with the HTTP check that
`alice` gets 202 and the reload runs. With `?now=1`, any user can bypass the
busy check and interrupt another user's running turn. `/shutdown` correctly
requires the bearer token.

Where: `miniagent/server/server.py` (`/restart` route).

### 6. Low: reminders ignore the source chat

`schedule_reminder` saves `source.chat_id`, but `Cron._run` always delivers to
the user's main chat (`chat_id_of(user_id)`). A reminder made from a side chat
appears in the main chat.

Where: `miniagent/reminders/create.py`, `miniagent/server/cron.py`.

### 7. Low: `/view/<id>` drops the chat parameter

The view page fetches `/file/<id>` without `?chat=`. For a side chat, the
server may look in another chat of the same user and return 404. The chat
overlay uses the chat-scoped `/file/` URL, so the overlay is not affected.

Where: `miniagent/web/view.js`, `miniagent/server/server.py` (`_view`).

### 8. Note: unused admin helper

`Handler._is_admin()` exists in `server.py` but is not called. `/doc` checks
`who.get("admin") is True` directly. This is dead code, not a behavior bug.

## Suggested fixes, in order

1. Scope agent file and shell tools to the caller's user folder, with an
   explicit allowlist for shared paths and an admin exception. This also
   covers `pdf_fill`, `run_python` and `run_terminal_command`.
2. Make `/restart` operator/admin-only, with the same bearer check as
   `/shutdown` (or an explicit admin check).
3. Make `gmail_latency` admin-only or always use the caller's user id.
4. Bind the per-user tools to the cron agent per job, set
   `toolbox.user_id = user_id`, and pass `user` to browser, coding and cron
   worklogs.
5. Resolve reminder delivery from the task's source chat, with main chat as
   the fallback.
6. Carry `?chat=` into the `/view` page's `/file/` fetch.
