# Configuration

**All configuration for server functions goes in `config/server.json`.**
Do not add a new config file under `tools/` or elsewhere for server settings.
Add a new section or field here, validate it in `miniagent/config.py` (and the
owning module if needed), and document it in this README.

Other files stay separate on purpose:

- `config/tools.json` — tool schemas the model reads to choose a tool. This is
  prompt content, not server settings.
- `config/qwen4.tiktoken` — tokenizer data, not a config file.
- `users/<user>/cron/task.json` — that user's live schedule.
- `users.json` — who may sign in (accounts, admin flag, Google subject).
  `admin: true` keeps the whole workspace for the agent's file and shell
  tools; other signed-in users get only their own `users/<id>/documents/`,
  `pages/`, `uploads/` and `scratch/` folders plus `groups/<group>/documents/`
  for groups they belong to, and shell/Python runs in a `bwrap` sandbox. No
  config lever turns this off; it follows the flag.
- `agents/<name>/agent.json` — one agent profile, kept with that agent.

## Files

| File | Purpose |
| --- | --- |
| `server.json` | This deployment's live settings. It holds credentials, so it is gitignored and created with mode `0600`. |
| `sample.server.json` | Committed template. Copy it to `server.json` and edit the copy. |
| `README.md` | This guide. |

`server.json` must be strict JSON: no comments and no trailing commas. The
loader rejects unknown keys and wrong types with a startup error, so a typo is
never silently ignored. Start from the template:

```bash
cp config/sample.server.json config/server.json
chmod 600 config/server.json
```

## Shape

```json
{
  "server": {},
  "provider": {
    "main": "strata",
    "strata": {},
    "ollama": {}
  },
  "google": {},
  "gmail": {},
  "knowledge": {},
  "user_prompt": {},
  "pages": {},
  "poker": {},
  "tools": {
    "websearch": {},
    "browser": {}
  }
}
```

Every section and field is optional. A missing `server.json` uses the generic
defaults. A section that is present but malformed, or that contains an unknown
key, stops startup with an error.

### `server`

Server-wide runtime settings.

| Field | Meaning |
| --- | --- |
| `host` | Bind address. Default `127.0.0.1`. |
| `port` | Listen port. Default `8765`. |
| `allow_hosts` | Extra `Host` header names the server accepts, for a proxy in front. |
| `context_tokens` | Context window compaction plans against. `0` turns compaction off. |
| `reasoning_effort` | New sessions' thinking level: `off`, `low`, `high` or `xhigh`. |
| `quiet_minutes` | Minutes after any chat turn ends before background model calls (Gmail triage, knowledge extraction, cron) may start. `0` disables. Default `15`. |
| `welcome_delay` | Seconds the typing dots show before each first-sign-in welcome message from a user's `welcome` list. `0` sends them back to back. Default `0.5`. |

### `provider`

Model provider settings. Every provider block stays in the file. `main` picks
the block in use, so switching backends is a one-value edit.

| Field | Meaning |
| --- | --- |
| `main` | Selected provider name: `ollama`, `openai`, `strata` or `opencode`. |
| `ollama`, `openai`, `strata`, `opencode` | One block per provider: `base_url`, `model`, and optional `api_key`. |

Precedence for a provider value is: CLI flag, `MINIAGENT_*` environment
variable, the selected provider block's field, then the generic fallback.
Each provider's API key belongs in that provider's own block. `ollama` and `strata` ignore a key but still
need a bearer value, so the code supplies `ollama` or `strata` when none is set.
`openai` requires a real key (`OPENAI_API_KEY`); `opencode` requires an OpenCode
Console key (`OPENCODE_API_KEY`). For OpenCode, use
`https://opencode.ai/inference/openai/v1` on pay-as-you-go or
`https://opencode.ai/inference/go/openai/v1` on Go. Free-tier models are only
served to the OpenCode client, so an API key needs a paid or Go workspace.

### `google`

Google OAuth client for sign-in. Set both `client_id` and `client_secret`
together; leave both empty to disable Google sign-in.

| Field | Meaning |
| --- | --- |
| `client_id` | OAuth web client id from the Google console. |
| `client_secret` | OAuth web client secret. |
| `redirect` | Registered sign-in redirect URI, for example `https://host/login/google`. |

`MINIAGENT_GOOGLE_CLIENT` can still point at a console JSON file and overrides
these values. `MINIAGENT_GOOGLE_REDIRECT` overrides `redirect`.

### `gmail`

Mailbox poller settings. It reuses the `google` OAuth client.

| Field | Meaning |
| --- | --- |
| `user` | Legacy owner of an old single-mailbox token file. Default `operator`. New connections are per signed-in user. |
| `poll` | Poll interval, for example `5m`. Default every 5 minutes. A poll only runs regex checks and queues mail. |
| `triage` | Model triage interval, for example `2h`. Default every 2 hours. The model drains queued mail on this tick. |
| `redirect` | Registered Gmail redirect URI, for example `https://host/gmail/google`. |
| `search.max_results` | Highest number of messages one `gmail_search` call may return, 1 to 50. Default `10`; a call without `max_results` asks for 5. |
| `search.body_chars` | Longest cleaned body excerpt per message, 50 to 4000 characters. Default `400`. |
| `attachment.max_mb` | Largest single attachment `gmail_attachment` may download, 1 to 100 MB. Default `10`. |

### `user_prompt`

Per-user behavior preferences from `users/<user>/user_prompt.md`, appended to
the main chat's system prompt on every request. The file is for how the
assistant should behave with that user (tone, length, format), not for facts,
appointments or other user data.

| Field | Meaning |
| --- | --- |
| `enabled` | Append the user prompt block to the main chat system prompt. Default `true`. |
| `max_chars` | Most characters of `user_prompt.md` that are appended, 100 to 10000. Default `2000`. |

### `pages`

Built web pages. The agent writes HTML/CSS/JS files under
`users/<user>/pages/`, and `GET /pages/<path>` serves the signed-in user's own
files (with HTML in a sandboxed origin).

| Field | Meaning |
| --- | --- |
| `enabled` | Serve `/pages/<path>`. Default `true`. Set `false` to turn the route off. |

### `skills`

Skill tools and their data under `skills/<skill>/` in the project root. Each
skill keeps a short index entry in `skill.json`, full instructions in
`SKILL.md`, and its data in `skills/<skill>/data/<user>/` (gitignored): the
original uploaded file plus an index file such as `swims.jsonl`. Franky gets
only the id, name and `summary` of each enabled skill in live context, and
reads `SKILL.md` through `read_skill(skill_id)` when needed.

| Field | Meaning |
| --- | --- |
| `enabled` | Offer the skill tools. Default `true`. Set `false` to turn every skill off. |
| `swim` | Swim skill block. `{"enabled": false}` turns the `record_swim` tool off. Default `true`. |

### `poker`

Online multiplayer Texas Hold'em at `/poker/`. Single player stays browser
only and does not use this section. Multiplayer uses one shared table; the
Python server runs the rules and payouts, and balances live in
`config/poker_player.json` (one row per player, added on first poker visit).
A player needs no `config/users.json` account: `/poker/login/google` gives a
poker-only Google session whose cookie is valid only under `/poker`. The
normal `/login/google` uses the same Google login: an account in `users.json`
signs in as before; any other Google account is refused the agent and offered
a link to `/poker/`, with a poker-only cookie set when poker is enabled. A signed-in
user can also open `/poker/` from the poker card icon beside the Gmail icon in
the chat drawer.

| Field | Meaning |
| --- | --- |
| `enabled` | Serve `/poker/` and its API. Default `true`. |
| `sb` | Small blind. Default `2`. |
| `bb` | Big blind, at least `sb`. Default `4`. |
| `start_stack` | Starting balance for a new poker player. Default `10000`. |
| `top_up` | Balance a busted seated player gets back. `0` turns top-ups off. Default `10000`. |
| `max_seats` | Seats at the shared table. Default `6`. |
| `min_players` | Seated players needed to deal a hand. Default `2`. |
| `turn_seconds` | Seconds before an idle player auto-checks or auto-folds. `0` disables. Default `60`. |
| `hand_delay_seconds` | Seconds the showdown result stays up before the next hand. Default `5`. |
| `redirect` | Registered Google redirect URI for poker sign-in. Default: the `google.redirect` URI with path `/poker/login/google`. The Google console must list it too. |

### `reminders`

Chat reminders, written by the `schedule_reminder` tool to the user's own
`users/<user>/cron/task.json`. A one-off reminder has a date and is removed
after delivery; a recurring reminder has weekdays and repeats.

The tool is offered only when the chat agent's `agents/<name>/agent.json` tool
list includes `schedule_reminder` (or is `"*"`).

| Field | Meaning |
| --- | --- |
| `default_time` | Local `HH:MM` used when the model omits the reminder time. Default `09:00`. |
| `push` | Also send a phone notification unless the tool call overrides it. Default `true`. |

### `todo`

Universal multi-purpose to-do lists. Data lives in its own SQLite database
(`todo/todos.db` by default) with three tables: `todo_lists`, `todo_list_access`
(an access control list only), and `todo_items`. The REST API is served under
`/api/todo/*` for the chat-drawer widget, and the agent tools
`todo_create_list`, `todo_add_items`, `todo_list_summary` and
`todo_update_item` are offered when the agent profile's tool list includes them
(or is `"*"`). Reminders stay in the existing cron system: an item only stores
`reminder_id`.

| Field | Meaning |
| --- | --- |
| `enabled` | Serve `/api/todo/*` and bind the todo tools. Default `true`. |
| `db_path` | Optional path for the todo database. Relative paths resolve from the project root. Default `todo/todos.db`. |

### `knowledge`

Scheduled knowledge extraction. A chat is read from its archive plus live
transcript, from the last successful per-chat checkpoint, after it has been idle
for `idle_minutes`, once at startup, and at `daily_at`. The first run for a chat
processes its whole history once. No extraction model call runs during a turn.

The knowledge tools are offered only when the chat agent's
`agents/<name>/agent.json` tool list includes them (or is `"*"`). Knowledge
injection is controlled by `"inject_knowledge": true` in that profile.

| Field | Meaning |
| --- | --- |
| `idle_minutes` | Minutes without a turn before that chat is extracted. `0` disables the idle pass. Default `5`. |
| `startup_catchup` | Scan live chats on server start and process anything after their checkpoints. Default `true`. |
| `daily_at` | Daily safety-net time in 24-hour `HH:MM`, or `""` to disable it. Default `03:00`. |
| `verify_day` | Weekday for the weekly re-check of stored knowledge, at `daily_at`. Full or three-letter name, or `""` to disable it. Needs `daily_at`. Default `sunday`. |
| `cleanup_day` | Weekday for the weekly no-model cleanup of deleted, extracted chats and duplicate data, at `cleanup_at`. Full or three-letter name, or `""` to disable it. Default `sunday`. |
| `cleanup_at` | Local `HH:MM` for the weekly cleanup, or `""` to disable it. Needs `cleanup_day`. Default `03:00`. |
| `cleanup_dedupe` | Also check every user and group knowledge store for duplicate active entries (same key, or same topic with equal or similar text) and remove them, keeping the newest. Also remove exact duplicate rows and duplicate aliases from `records.db`. No model call. Default `true`. |
| `verify_web` | Let verification call `web_search` to check external facts (versions, prices, documentation, public information). Default `true`. Needs `tools.websearch` set up; without it external facts are left unchanged. |
| `verify_checks` | Let verification inspect the workspace and run tests or commands for entries about this assistant's own tools, code or behavior (for example a fixed bug). Default `true`. It never edits files. |
| `verify_max_steps` | Most model steps per entry when tools are used, 1 to 20. Default `6`. |
| `verify_max_entries` | Most active entries checked per user in one weekly run, 1 to 500. Default `100`. |
| `worklog` | Write `knowledge_qa` worklogs under `agents/knowledge_qa/worklog/<user>/`: one line for each daily pass, and per-entry results with reasons for each weekly verify. Default `true`. |
| `groups` | Shared knowledge groups: a list of `{"name": ..., "type": ..., "users": [...]}` objects, e.g. `[{"name": "sbhome", "type": "family", "users": ["binzhu", "sherry"]}]`. `name` is an arbitrary display name; `type` is optional; `users` is a non-empty list of user ids. The safe folder key is derived from `name` (for example `sbhome`). Each group has its own folder at the repo root `groups/<key>/`: shared documents in `groups/<key>/documents/` (served at `/doc/g/<key>/...`) and knowledge in `groups/<key>/knowledge/`. Old `users/_groups/<key>/` trees move there once at startup. Empty keeps knowledge personal only. Default `[]`. |

Compaction does not run a separate knowledge model call: archived segments are
part of the next idle, startup or daily pass. A failed model call leaves the
checkpoint unchanged, so the same messages are retried later.

Deleted chats stay in the extraction set until a pass reaches the end of the
chat; the chat is then marked extracted. On the weekly cleanup pass (default
Sunday 03:00, no model call) the server removes the transcript, uploads and
memory archive of every deleted, extracted chat, clears its knowledge
checkpoint and forgets its chat list entry. A file error leaves the entry in
place for the next week's run. With `cleanup_dedupe` on, the same pass also
checks every user and group knowledge store for duplicate active entries and
removes them (the newest entry in each group stays), and removes exact
duplicate rows and duplicate entity aliases from each user's `records.db`.

Both scheduled passes belong to the `knowledge_qa` agent
(`agents/knowledge_qa/`). The daily pass writes a one-line worklog per user.
Weekly verification runs inside the same worker after the daily pass on
`verify_day`. It sends the user's newer chat messages as evidence. When tools
are enabled, the model may also search the web for external facts, or inspect
the workspace and run a targeted test or command for entries about this
assistant itself. A clear contradiction supersedes the old entry with a
corrected one (`source: "verify"`); confirmed entries and entries with no
usable evidence stay unchanged. Each weekly run writes a worklog with every
entry result and reason, and lists each invalidated entry with its old text,
new text and why. Verification uses the extraction model; when `verify_web`
or `verify_checks` is on, that model must support tool calls.

`knowledge.groups` shares selected knowledge with a group of users. A member's
prompt injection and `search_knowledge` include their personal store plus every
group store they belong to. `knowledge_write` takes an optional `group` name to
save directly to a shared group; the scheduled extractor also sees the member's
group names and may set `group` on a candidate meant for the whole group. An
unknown group name is refused by the tool and ignored (saved as personal) by
extraction. A non-member never sees a group store.

```json
"knowledge": {
  "groups": [
    {"name": "sbhome", "type": "family", "users": ["alice", "bob"]}
  ]
}
```

`knowledge.extract` points extraction at a separate chat model provider, so
background distillation does not share the main chat model. Every field is
optional; an absent or empty block reuses the main chat provider.

| Field | Meaning |
| --- | --- |
| `provider` | Provider block name for defaults: `ollama`, `openai`, `strata` or `opencode`. Default: the main provider. |
| `base_url` | OpenAI-compatible endpoint. Default: from that provider block (`knowledge.extract.provider` or the main provider). |
| `model` | Model name. Default: from that provider block. |
| `api_key` | Optional bearer value. Default: from that provider block. |
| `_comment` | Optional note for humans. The loader ignores it. |

`knowledge.embed` adds an optional embedding layer for ranking. Entries stay
the source of truth; the vectors are a derived cache in
`users/<user>/memory/knowledge/vectors.jsonl` that can be deleted and rebuilt.
Search and injection become keyword plus meaning; if the endpoint fails, they
fall back to keyword only.

| Field | Meaning |
| --- | --- |
| `enabled` | Turn semantic ranking on. Default `false`. |
| `base_url` | OpenAI-compatible endpoint; an Ollama server uses `http://host:11434/v1`. |
| `model` | Embedding model name, e.g. `embeddinggemma`. |
| `api_key` | Optional bearer value; defaults to `ollama`. |

When `enabled` is true, both `base_url` and `model` are required, or startup
fails with a `ConfigError`.

### `tools.websearch`

Web search provider selection. Every provider block stays enabled, credentials
included. `provider` names the block in use.

| Field | Meaning |
| --- | --- |
| `provider` | Selected backend: `searxng`, `serper`, `serp` or `contextdev`. |
| `searxng` | `base_url` for your own SearXNG instance. No key. JSON format must be enabled. |
| `serper` | `api_key` from serper.dev. |
| `serp` | `api_key` from SerpApi. |
| `contextdev` | `api_key` from Context.dev. Empty works on the free tier. |

A missing block, or a selected provider with an empty required key, means the
`web_search` tool is not offered. An unknown provider, missing selected block,
unknown setting, or bad JSON is a startup error. Whole-block `//` comments are
accepted only when a standalone JSON file is passed to the tool loader; in
`server.json` use strict JSON.

### `tools.browser`

Browser tool settings. `engine` selects the implementation:

- `custom` — built-in Chrome DevTools Protocol driver (default).
- `browseruse` — optional third-party `browser-use` package.

Shared fields:

| Field | Meaning |
| --- | --- |
| `engine` | `custom` or `browseruse`. |
| `chrome` | Full path to Chrome, Chromium, Edge or Brave. Empty searches `CHROME_PATH` and usual install locations. A set path that is not executable is a startup error. |
| `headless` | `true` runs with no window; `false` needs a desktop session. |
| `timeout_seconds` | Per page operation for the custom engine. |

`custom` block:

| Field | Meaning |
| --- | --- |
| `max_steps` | Fallback step budget when no agent profile supplies one. |
| `max_page_chars` | Maximum page text in one snapshot. |
| `user_agent` | Extra User-Agent string. Empty keeps Chrome's own. |
| `headers` | Extra HTTP headers on every request. |

`browseruse` block:

| Field | Meaning |
| --- | --- |
| `max_steps` | Fallback model-request budget for a whole browse. |
| `timeout_seconds` | Whole-run timeout. |
| `use_vision` | Send screenshots to the model. Default `false`. |
| `judge` | Run the browser-use judge. Default `false`. |
| `model`, `api_key`, `base_url` | Optional separate model. Empty reuses the main provider. |

The step budget for a real server run normally comes from
`agents/browser/agent.json` (`max_steps`), which overrides both engine blocks.
A missing or empty `tools.browser` block means the browser tool is not offered.

### `tools.read_document`

Limits for the `read_document` tool, which reads PDF, Word, Excel,
PowerPoint, markdown and text files as text.

| Field | Meaning |
| --- | --- |
| `max_chars` | Most characters one call returns, 500 to 20000. Default `10000`. |
| `max_pages` | Most pages one call reads, 1 to 100. Default `20`. |

A missing or empty block keeps the defaults. The toolbox also caps every
tool result at 10000 characters.

### `tools.trashcan`

Backup before delete for the workspace `delete_file` tool. A removed file or
folder is moved to `trashcan/<user>/<YYYYMMDD-HHMMSS>/<original path>` instead
of being deleted outright. `trashcan/` and `groups/` are runtime data and
ignored by git.

| Field | Meaning |
| --- | --- |
| `trashcan` | Keep a backup before deleting. Default `true`. Set `false` to delete without a backup. |

### `tools.smb`

One `smb` tool works on an SMB server and its shares. It takes an `action`: `credentials` lists credential names, `shares` lists the shares a credential can reach, `list` lists a folder, `read` reads a text file (or base64 bytes with `binary: true`), `write` writes a text file, `update` appends, prepends or replaces a text file, `mkdir` creates a folder, `move` renames or moves one file and creates missing destination folders, `delete` removes one file, and `tags` reads ID3 tags from an MP3 file. The tool connects on the server side with a credential file from the secrets folder; the model never receives the password or server login. Workspace file tools, `run_python`, `run_terminal_command` and `list_dir` refuse the secrets folder.

A credential file may set `shares` to a list of share names. The model then picks one with the `share` argument of `list`, `read`, `write`, `update`, `mkdir`, `move`, `delete` and `tags`, and `shares` lists them. The optional `share` field is the default used when the model does not name a share. A share that is not in the credential's list is refused. To reach shares that need another login, add a second credential file.

The credentials are per user: each user has `users/<user>/secrets/` (mode `700`), and the SMB tool reads `<user>/secrets/smb/<name>.json` for the signed-in user. Only admin users get the SMB tools. Every user's `secrets/` folder is blocked from workspace file tools, `run_python`, `run_terminal_command` and `list_dir`, so a later tool can use the same folder.

| Field | Meaning |
| --- | --- |
| `enabled` | Offer the SMB tools to admin users. Default `false`. |
| `max_read_chars` | Most characters the `read` action returns, 500 to 20000. Default `10000`. |
| `max_file_mb` | Largest file `read`, `write` or `update` may move, 1 to 100 MB. Default `10`. |
| `timeout_seconds` | SMB connection timeout, 5 to 300 seconds. Default `30`. |
| `allow_write` | Allow `write`, `update`, `mkdir`, `move` and `delete` actions. Default `true`. Set `false` to make the share read-only. |
| `allow_delete` | Allow the `delete` action. Default `true`. Set `false` to keep writes and moves but block deletion. |

The `smb` tool needs the optional `smbprotocol` package (`python3 -m pip install smbprotocol`). A missing package returns a tool error, not a startup error.
