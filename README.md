# Franky — a helpful family assistant agent

Franky is a helpful family assistant agent designed for family operation and
coordination. It is not a model with superpowers: it is a **loop** that lets a
model ask for actions, plus a **harness** that performs them and decides when
to stop. The harness is dependency-free Python — streaming over plain
`http.client`, no SDKs — and every layer is kept readable on its own.

```
miniagent/
├── agent/           # the runtime: profiles, prompt, loop, tools, providers
│   ├── agents.py    # agent profiles: agents/<name>/agent.json
│   ├── app.py       # flags → a runnable agent, shared by the CLI and the server
│   ├── harness.py   # the loop, the message history, the guards
│   ├── tools.py     # the agent's hands: Python implementations + dispatch
│   ├── providers.py # the only code that talks to a model (OpenAI-compatible)
│   ├── clock.py     # today's date, the one live-context line that moves
│   ├── context.py   # the trailing live-context message (date, step budget)
│   ├── compaction.py # moving the model's window once history passes 80% of it
│   ├── archive.py   # a copy of what left the window, on disk as numbered segments
│   ├── tokenizer.py # token estimates and per-model counters
│   └── worklog.py   # a sub-agent's whole record, kept out of the chat
├── server/          # the transport and chat service
│   ├── server.py    # HTTP: commands, SSE, the web UI, sign-in
│   ├── session.py   # the long-lived form of the pieces above
│   ├── chats.py     # which chats each user has, and what they are called
│   ├── conversation.py # a transcript and where it is kept
│   ├── events.py    # sequence numbers, replay ring, subscribers
│   ├── lease.py     # who is allowed to drive a conversation
│   ├── users.py     # the user list, and cookie logins that name one
│   ├── userdata.py # one folder per user under users/<id>/
│   ├── user_migration.py # one-time move of old shared data into users/
│   ├── cron.py      # scheduled proactive messages
│   └── oauth.py     # Google sign-in, authorization-code flow
├── config.py        # loads prompts, tool schemas and machine settings
├── log.py           # one line per event, to the terminal or a file
├── schedule.py      # atomic read/add/update/remove for users/<user>/cron/task.json
├── gmail/           # watch one Gmail mailbox and triage new mail
│   ├── auth.py      #   one mailbox OAuth token file, separate from sign-in
│   ├── accounts.py  #   per-user tokens in users/<user>/gmail/token.json
│   ├── manager.py   #   one poller per connected user
│   ├── api.py       #   Gmail REST: profile, history, messages
│   ├── message.py   #   one Gmail message -> Email record
│   ├── clean.py     #   HTML, quoted replies and signatures out of the body
│   ├── prefilter.py #   regex pass: one-time codes and ads, skipped at poll time
│   ├── queue.py     #   durable queue of mail waiting for the model pass
│   ├── state.py     #   historyId cursor, processed ids, pending notices
│   ├── records.py   #   users/<user>/memory/email/: records, orders, quarantine
│   ├── reminders.py #   reminder dates and edits to the cron schedule
│   ├── triage.py    #   the email triager sub-agent and its JSON outcome
│   ├── service.py   #   the poll loop and the outcome handlers
│   ├── search.py    #   on-demand Gmail search for the chat agent
│   ├── attachments.py #  attachment parts, saved and read under a stable key
│   └── tools.py     #   binds gmail_search and gmail_attachment per user
├── records/         # dated records per user in one SQLite file
│   ├── store.py     #   records + entity aliases: records.db (users/<user>/memory/)
│   └── tools.py     #   save_record and get_records tool bindings
├── attachments/     # what a turn may carry besides text
│   ├── protocol.py  #   what a format is
│   ├── limits.py    #   byte, page and per-turn caps
│   ├── paged.py     #   the PDF/Office “text or pixels, per page” machine
│   ├── registry.py  #   the format table, and /capabilities
│   ├── store.py     #   ids, paths, caches — knows no format
│   ├── read.py      #   read_document: text out of PDF/Office/text files
│   └── formats/     #   one module per kind; dropping one in registers it
├── web/             # index.html, login.html, app.js, chatlist.js, docview.js, manifest, sw.js, icons/
config/
├── README.md                # rules and field guide; new server settings go here
├── sample.server.json       # generic server settings; copy to server.json
├── server.json              # this deployment's addresses, credentials and tool settings (gitignored)
└── tools.json               # the schemas the model reads to choose a tool
agents/                      # one folder per agent: profile, policy and worklog
├── franky/                  # the main chat agent
│   ├── agent.json               # prompt, max_steps, tools
│   ├── sample.system_prompt.md  # neutral template; copy to system_prompt.md
│   ├── system_prompt.md         # live persona (gitignored)
│   └── worklog/                 # handoff notes; the chat record lives elsewhere
├── browser/                 # the browsing sub-agent
│   ├── agent.json
│   ├── system_prompt.md
│   └── worklog/             # one JSONL file per run (gitignored)
├── coding_agent/            # the coding sub-agent
│   ├── agent.json
│   ├── system_prompt.md
│   └── worklog/             # one JSONL file per run (gitignored)
├── cron/                    # the scheduled-jobs agent
│   ├── agent.json
│   ├── system_prompt.md
│   └── worklog/
└── email_triager/           # the email triage sub-agent
    ├── agent.json
    ├── system_prompt.md
    └── worklog/<user>/      # one JSONL file per run (gitignored)
cron/
└── sample.task.json         # committed example schedule shape (live files are in users/<user>/cron/)
tools/
├── tls-dev/                 # throwaway local-CA rig (retired)
├── websearch/               # the web_search tool: one interface, one file per provider
│   ├── base.py              # the interface: SearchRequest, SearchResult, SearchProvider
│   ├── contextdev.py        # Context.dev backend (one file per provider)
│   ├── searxng.py           # self-hosted SearXNG backend (one file per provider)
│   ├── serpapi.py           # SerpApi backend (one file per provider)
│   ├── registry.py          # provider name → class
│   └── config.py            # reads the tools.websearch block
└── browser/                 # the browser tool: one interface, two engines
    ├── config.py            # engine choice, tools.browser block, finding Chrome
    ├── errors.py            # the one browser failure type
    ├── summary.py           # summary cap + footer shared by both engines
    ├── custom/              # dependency-free CDP engine (the default)
    │   ├── ws.py            # a minimal WebSocket client (CDP speaks WebSocket)
    │   ├── cdp.py           # launch Chrome, open a tab, drive it over CDP
    │   ├── snapshot.py      # page text + numbered interactive elements
    │   └── agent.py         # the browsing sub-agent: own transcript and budget
    └── browseruse/          # adapter for the optional browser-use package
        └── agent.py
main.py              # CLI: a conversation with the agent
agentctl.py          # start, stop and attach to the server
```

**Adding a file format is one file.** Create
`miniagent/attachments/formats/<kind>.py` exporting a `FORMATS` tuple; the
upload route, the store, `/file/<id>`, and the browser's picker, hints and
limits all read that table. There is no second list to update.

**Persistence is one file per conversation.** A `Conversation` takes a
`TranscriptStore`: the server passes `FileTranscriptStore`, which loads the
chat at startup and rewrites `users/<user>/transcripts/<chat>.json` at the end of
every turn — `operator.json` for the operator, `<user>.json` for everyone else.
`NullTranscriptStore` stays the default for callers that want a conversation
that dies with the process. An event bus and a lease are already separate
objects, so the server's `ChatRegistry` gives each user their own `Session`.

---

## 1. The three pieces

| Piece | Role | In an LLM analogy |
| --- | --- | --- |
| **Model** | proposes the next message or tool call | the policy |
| **Tools** | actually read files, write files, run code | the actuators |
| **Harness** | runs the loop, keeps memory, enforces limits | the runtime / OS |

The model never executes anything. It emits JSON saying *"call `write_file`
with these arguments"* and the harness decides whether and how to do that.
That separation is the whole trick: it is also the security boundary.

---

## 2. The agent loop

```
            ┌──────────────────────────────────────────┐
 task ────► │ messages = [system, user(task)]          │
            └───────────────────┬──────────────────────┘
                                ▼
                    ┌───────────────────┐
                    │ model.complete()  │◄──────────────┐
                    └─────────┬─────────┘               │
                              ▼                         │
                 ┌────────────────────────┐             │
                 │ tool calls requested?  │             │
                 └───────┬────────┬───────┘             │
                      no │        │ yes                 │
                         ▼        ▼                     │
                    ┌────────┐  ┌──────────────────┐    │
                    │ answer │  │ run each tool    │    │
                    │  done  │  │ append results   │────┘
                    └────────┘  └──────────────────┘
```

Five details that make it actually work:

1. **The transcript is the memory.** Every turn resends the whole message list:
   the task, each assistant message, each tool call, each tool result. The model
   is stateless; continuity lives in the harness.
2. **Tool results must be linked by id.** A `tool` message carries
   `tool_call_id`. Drop it and the model can't tell which answer belongs to
   which request.
3. **Errors are data.** A failed tool returns `"ERROR: ..."` as text rather than
   raising. The model reads it, fixes its arguments, and continues — that is
   where most of an agent's apparent "intelligence" comes from.
4. **It must be able to stop.** A step budget (`max_steps`) is not optional.
   Loops that can't stop are how agents spend your budget forever.
5. **You need to see it.** `on_event` reports `start / assistant / delta /
   tool_result / tool_skipped / final / stop`. Without this trace you are
   debugging blind.
6. **Repeated calls are free to absorb.** Small models often re-issue the call
   they just made instead of reading its result. The harness remembers each
   `(tool, arguments)` signature and answers an immediate repeat with the cached
   result plus a nudge, instead of running the tool again.

Two channels, not one: thinking models (gemma4, gpt-oss, deepseek-r1) return
chain-of-thought in a separate `reasoning` field. The harness shows it as
`thinking` and keeps it out of the transcript, so the model is never fed its own
internal monologue back as if it had said it out loud.

---

## 3. Run it

No dependencies. The CLI is a conversation: start it, then keep typing. The
agent keeps the transcript and resends it on every turn, so it remembers what
it just did — including the files it read.

```bash
python3 main.py
```

```
you>      list this folder
...
you>      now summarise what those files do
```

`quit`, `exit`, or Ctrl-D ends it. A task given on the command line becomes the
first message, which is the one-shot form — piped stdin ends the loop after it:

```bash
python3 main.py "list this folder and summarise what it does"
```

With a real model (any OpenAI-compatible endpoint):

```bash
export OPENAI_API_KEY=sk-...
python3 main.py "write a prime checker in check.py and test it with 97"
```

### The server: start and stop without attaching

A conversation you want to keep lives in a server process, not in the terminal.
`agentctl.py` starts it in the background, then stops it — neither command
attaches, so both return as soon as they are done:

```bash
python3 agentctl.py start                 # background, logs to .miniagent/server.log
python3 agentctl.py status                # state, owner, context size
python3 agentctl.py restart               # stop, then start again
python3 agentctl.py stop                  # graceful; waits for a running turn
python3 agentctl.py stop --now            # don't wait
```

`restart` re-reads `config/server.json`, so editing the endpoint, model, host or
context there takes effect on the next restart. The server reads that file
itself and `agentctl` passes only flags it was actually given, so a normal
launch is just `python3 -m miniagent.server` and `ps` shows overrides rather
than a copy of the config. Flags the file cannot express (`--workspace`,
`--max-steps`, `--system-prompt`, `--tools`) are carried over from the running
server when they differ from their defaults, and any flag you pass overrides
both (`restart --now --port 9000`).

Attaching is a separate, explicit command — closing that terminal leaves the
session running:

```bash
python3 agentctl.py attach                # connect this terminal
python3 agentctl.py serve                 # start if needed, then attach
```

`start` accepts the same flags as `main.py`, plus the web UI options
(`--host 192.168.1.20 --allow-host <name>`, see below), and passes on only the
ones you give it — everything else comes from `config/server.json`. Running
`python3 -m miniagent.server` directly is the foreground form: it blocks the
terminal, and is meant for debugging the server itself.

To reach one server from both the machine itself and the LAN, bind every
interface with `--host 0.0.0.0` (or `::`). The `Host` guard then also accepts
the machine's own hostname and interface addresses, so
`http://localhost:8765` and `http://<lan-ip>:8765` both work. A specific bind
address only listens there: `--host 192.168.1.20` will not answer on
`localhost`. There is still no TLS or password, so keep this to a trusted
network.

### The icon on your phone

The page is a PWA: `web/manifest.webmanifest` plus `web/sw.js` and
`web/icons/` make it installable, and installed it opens without an address
bar. **iPhone/iPad:** open the URL in Safari, Share → *Add to Home Screen*.
**Android:** Chrome needs a secure context to offer *Install app*, so plain
`http://<lan-ip>:8765` will not do — put HTTPS in front of the server (a
reverse proxy with a real certificate, a Tailscale `serve` name, or an SSH
tunnel ending in TLS) and make sure its `Host` header reaches the server, which
checks it. The service worker caches only the shell, so an installed app still
needs the server running to talk to the agent.

### Push notifications

The installed app can ring even when it is closed: a scheduled job's answer
is delivered as a web push notification showing the icon, the title
("Franky") and the full message; tapping it opens the chat. Notifications are
toggled from the **bell in the chat drawer** (☰): a slashed bell means
notifications are off — click it to enable, and on first enable the browser
shows its permission prompt; an unslashed bell means notifications are on —
click it to turn them off. If a prompt was dismissed or denied, allow
notifications from the browser's site settings, then toggle the bell again.

Notes for the family:

- **iOS (iPhone/iPad):** push only works for a PWA **installed to the Home
  Screen** (Safari → Share → *Add to Home Screen*), and only on iOS 16.4+.
  The plain Safari tab gets no notifications — the Home Screen install is a
  hard requirement for the bell to do anything on iOS.
- **Android/desktop:** Chrome and Edge work in any tab, but push needs a
  secure context, so plain `http://<lan-ip>:8765` will not do — put HTTPS in
  front of the server (see the proxy section above).
- Each user has a VAPID key in `users/<user>/push/vapid.json` and subscriptions
  in `users/<user>/push/subscriptions.json`. Both are local state — deleting
  them just means re-subscribing the devices.
- Sending needs the `pywebpush` package (`pip install -r requirements.txt`);
  without it, the server logs the send failure and everything else works.

### Email (Gmail)

Each signed-in user can connect their own Gmail mailbox from the ✉ icon in the
chat drawer. A poker card icon beside it opens the poker game at `/poker/`.
The server then watches each connected mailbox in the background
with its own poller; every record, reminder and notification belongs to that
user. New mail in INBOX is fetched through Gmail's history API. The 5-minute poll
runs only regex checks: one-time codes and ads are dropped, and the other mail
is saved to a durable queue `users/<user>/gmail/queue.json`. The model pass
runs on its own interval (default 2 hours) and reads that queue with a small
email triager sub-agent (`agents/email_triager/`). No model call happens when
the queue is empty. A new mail can wait up to 2 hours for the model, so urgent
notices can arrive that much later. The triager decides what the mail is; the
Python side applies the result:

- **urgent / deadline with action** → a short notification in the main chat
  (and a phone push), plus a reminder task,
- **reminder dates** → 09:00 local time, 2 days before a normal due date, 7 days
  before a birthday, or the triager may choose up to 15 days before for
  something far away; a date already past is reported as overdue, never
  scheduled in the past,
- **event** → reminder is a chat message only (`push: false` in the task),
- **informational** → appended to `users/<user>/memory/email/records.jsonl`,
- **order confirmation** → appended to `users/<user>/memory/email/orders.jsonl`,
- **low confidence, bad JSON or a triager failure** → appended to
  `users/<user>/memory/email/quarantine.jsonl` for manual review,
- a new mail in the same thread can update or cancel that thread's reminder
  (only tasks this feature created can be touched).

The first poll starts from the mailbox's current `historyId`; old mail is not
backfilled. Each user has a token in `users/<user>/gmail/token.json` (mode 0600)
and a cursor in `users/<user>/gmail/state.json` beside `queue.json`, so a
restart or a failed poll never processes a message twice, and queued mail
stays waiting for the next model pass. The triager has no tools; it returns one
JSON object, and the poller sends a notification only when `notify.needed` is
true. Its full transcript goes to `agents/email_triager/worklog/<user>/`. Old Gmail token files move into
`users/<user>/gmail/` once on startup.

Setup:

1. In the Google Cloud console for the sign-in client, enable the **Gmail API**
   and add the scope `https://www.googleapis.com/auth/gmail.readonly`. Add
   `https://<your-host>/gmail/google` to the client's **Authorized redirect
   URIs** beside `/login/google`, and make sure your Google account is a test
   user (in Testing mode refresh tokens expire after 7 days; a published app
   needs verification for this restricted scope).
2. In `config/server.json`, set the `gmail` block: `poll` (e.g. `5m`) and
   `redirect` (`https://<your-host>/gmail/google`). `user` is only the owner of
   an old single-mailbox token file; new connections are per user.
3. Restart the server. Each user signs in, opens the chat drawer (☰), and
   clicks the slashed ✉ Gmail icon. Approve read-only access. The token is
   saved in `users/<user>/gmail/token.json` (mode 0600), the icon becomes a full
   envelope, and that user's poller starts at once.

The email code needs no `pip` package; the OAuth client is the same
`google` block in `config/server.json` that sign-in uses.

**Search and attachment tools:** `gmail_search` lets the chat agent search the user's own connected mailbox for past mail. It uses Gmail search syntax (`from:alice@example.com after:2026/01/01`, `subject:invoice has:attachment`, `is:unread newer_than:7d`) and returns date, sender, subject, message id, attachment names and a short cleaned body excerpt. `gmail.search.max_results` (default 10, 1–50) caps results per call; `gmail.search.body_chars` (default 400, 50–4000) caps each excerpt. `gmail_attachment` lists one message's attachments with their attachment ids, then downloads a chosen attachment and returns a markdown download link. Saved files live in `users/<user>/gmail/attachments/` and are served only to that signed-in user at `/gmail/attachment/<key>`. `gmail.attachment.max_mb` (default 10, 1–100) caps each download. Both tools answer only for a connected mailbox; a signed-in user with no token gets a clear "not connected" error. Each user's tools read only that user's token.

**Reading documents:** `read_document(path, start_page?, end_page?)` returns the text of a PDF, Word, Excel, PowerPoint, markdown or text file in the workspace, such as a saved email attachment. Pages without a text layer (scans) say so and need OCR or vision; images are not read. `tools.read_document.max_chars` (default 10000, 500–20000) caps one call's text; `tools.read_document.max_pages` (default 20, 1–100) caps pages per call.

**SMB shares:** the `smb` tool reaches an SMB share with credentials stored outside the model's view. It takes an `action`: `credentials`, `shares`, `list`, `read` (text, or base64 bytes with `binary`), `write`, `update`, `mkdir`, `move` (rename or move a file), `delete` or `tags` (read ID3 tags from an MP3). Credential files live in each user's own `users/<user>/secrets/smb/<name>.json`; a credential can list several shares under `shares`, and the model picks one with the `share` argument. The tool reads that file, opens the connection and returns only file data. The model never sees the password. Only admin users get the SMB tools. Every user's `secrets` folder is blocked from workspace file tools and shell commands, so other tools can use it later. Turn the tools on with `tools.smb.enabled` in `config/server.json`. See `users/<user>/secrets/README.md` and `config/README.md`.

**Built web pages:** the agent can build HTML/CSS/JS pages under `users/<user>/pages/` (using `write_file` or `run_terminal_command`) and the user opens them at `/pages/<path>`. `GET /pages/` serves `index.html`; a directory serves its own `index.html`. The route is signed-in only and reads only that user's `pages/` folder. HTML is sent in a sandboxed origin (`Content-Security-Policy: sandbox allow-scripts allow-forms ...`), so page scripts run but cannot read the login cookie or call same-origin APIs. Assets need no sandbox rule; common web MIME types are served. Set `pages.enabled` to `false` in `config/server.json` to turn the route off.

### Skills

Small, self-contained jobs live under `skills/<skill>/` in the project root,
with their data in `skills/<skill>/data/<user>/`. See `skills/README.md`.
The first skill is **swim data recording**: a `.tcx` file (Garmin Training
Center XML) uploads as a document attachment, and the `record_swim` tool
saves the original file unchanged plus an index record in
`skills/swim/data/<user>/swims.jsonl` with every activity and lap field.
Franky sees only a short skill index in live context (id, name, one-line
summary) and calls `read_skill(skill_id)` to read the full `SKILL.md` only
when needed. `skills.enabled` and `skills.swim.enabled` in
`config/server.json` control it.

### Cron task fields

A task can also carry these optional fields:

- `when.date`: a `YYYY-MM-DD` one-off date beside `when.at`.
- `once: true`: delete the task after delivery (needs `when.date`; a one-off
  already due still fires on the next tick, so downtime and late-added tasks
  are not lost).
- `push: false`: deliver the chat message without a phone notification.
- `failure_mode: "queue"`: keep an undeliverable job in `users/<user>/cron/queue.json` and
  retry on later ticks, up to 3 attempts and 24 hours. The default `ignore` is
  the old best effort.

### HTTPS behind a reverse proxy (SWAG)

The server stays plain HTTP and knows nothing about certificates; SWAG (nginx +
Let's Encrypt) terminates TLS for `agent.example.com` and proxies to it. The
server must answer to the name the proxy forwards:

```
python3 agentctl.py restart --host 0.0.0.0 --allow-host agent.example.com
```

`--host 0.0.0.0` is only needed when SWAG runs on another machine or in a
container without host networking; on the same host keep `127.0.0.1`. With a
Google client configured, the host in its registered redirect URI is accepted
automatically, so `--allow-host` is belt and braces there.

The proxy conf (SWAG keeps them in `/config/nginx/proxy-confs/`) must preserve
the `Host` name and must not buffer `/events`, the SSE stream the page lives on:

```nginx
server {
    listen 443 ssl;
    listen [::]:443 ssl;
    server_name agent.example.com;

    include /config/nginx/ssl.conf;

    client_max_body_size 25m;   # uploads are base64: a 12 MB file is ~16 MB

    location / {
        include /config/nginx/proxy.conf;
        include /config/nginx/resolver.conf;
        set $upstream_app 192.168.1.20;
        set $upstream_port 8765;
        set $upstream_proto http;
        proxy_pass $upstream_proto://$upstream_app:$upstream_port;

        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_http_version 1.1;
        proxy_set_header Connection "";

        proxy_buffering off;      # otherwise events arrive only at turn end
        proxy_cache off;
        proxy_read_timeout 3600s;   # a stream can idle between turns
    }
}
```

Without `Host $host` the page answers 403 `forbidden_host`, because the guard
trusts names, not addresses. The server also sends `X-Accel-Buffering: no` on
`/events`, which nginx honours even without the `proxy_buffering off` line —
keep both, since the header is nginx-specific and the directive covers the rest.
Buffering is why a proxied page shows no typing dots and then the whole answer
at once: nginx holds small SSE writes until its buffer fills.

The throwaway CA rig in `tools/tls-dev/` is retired now that a real certificate
is in front. Stop it once with `tools/tls-dev/stop.sh`, and remove *miniagent
temporary CA* from any phone that trusted it; the scripts and the generated
files in `.miniagent/tls/` can then be deleted.

### Checking the context budget

Every turn resends the whole transcript, so it grows, while the model's window
does not. `/context` shows what the next request would send:

```
you      /context

context   6 messages, 14,203 chars ~ 3,551 tokens

  system prompt             1     1,204 chars  ~   301 tok
  tool schemas              4     3,905 chars  ~   977 tok
  user messages             3        86 chars  ~    22 tok
  assistant messages        2       640 chars  ~   160 tok
  assistant tool calls      2       112 chars  ~    28 tok
  tool results              2     8,256 chars  ~ 2,064 tok
  total                           14,203 chars  ~ 3,551 tok
```

The answer is local: no request is made, no tokens are spent, and it works with
the server down. Sizes are exact character counts. The token column comes from the model's own
tokenizer when `tiktoken` is installed and the model has a vocabulary file in
`miniagent/agent/tokenizer.py`'s map — today that is Qwen4, from
`config/qwen4.tiktoken`; otherwise it is `chars / 4`. The last line says
which one was used, so a number is never presented as exact when it is not.
Tool results dominate most long sessions, so that is the row to watch.

### History that survives a restart

The server keeps one chat per user and writes each to
`users/<user>/transcripts/<chat>.json` at the end of every turn — a temporary
file, then a rename, so a crash mid-write leaves the previous transcript intact
instead of a truncated one. The file holds
the **newest sealed segment plus the live window** — no system prompt, no
summary — plus `seal`, a count of the messages at its front that have left the
model's window, and `base_seq`, the archive segment they came from. Older
messages live only in `users/<user>/memory/archive/`, so a long chat does not store
its whole history twice. The context is `system + latest summary + window`.
Starting the server again resumes them:

```
$ python3 agentctl.py restart
resumed binzhu: 431 messages (context 24) from /…/users/binzhu/transcripts/binzhu.json
context: binzhu maxContext 16,384: compacting at 13,107 of 16,384 tokens (exact: qwen4)
```

`/reset` is the only thing that clears the transcript: it empties the file and
the context, and deletes the file. The sealed segments in `users/<user>/memory/`
survive as the record (see *Auto compaction*). Scrolling up loads older segments
in the page only; a reload starts again from the newest segment plus the live
window. Only message text and attachment *ids* are stored: the bytes stay
in the upload store, which re-indexes them on first use, so history costs
kilobytes rather than megabytes of base64. Files that neither the transcript
nor any sealed segment names are deleted at startup.

A transcript is saved only after a turn **finished**, which is why a stored one
is always valid to send: no assistant message is left waiting for a tool result
that never arrived. Nothing is saved mid-turn, so a killed server loses at most
the turn it was running.

### Durable knowledge (cross-chat memory)

Each user has one knowledge store shared by all their chats:
`users/<user>/memory/knowledge/`.

```
knowledge/
  entries.jsonl      # append-only raw log, one entry per line, never edited
  index.jsonl        # derived snapshot: active/superseded, counters, last_used
  hot.md             # small always-injected tier + manually pinned lines
  checkpoints.json   # per-chat position of the last completed extraction pass
  vectors.jsonl      # derived embedding cache (only when knowledge.embed is on)
```

Entries are `fact`, `preference`, `decision` or `lesson`, with a short `text`,
topic, optional stable `key`/`value`/`unit`/`as_of`, and provenance (`chat_id`,
`from_seg`/`to_seg`, `source`). `chat_id` records where an entry came from; it
does not restrict which chat sees it. A repeated observation reinforces an
entry and a conflicting one supersedes it through a `previous` chain, so the
raw log stays append-only and `index.jsonl` can be rebuilt from it.

Writes happen two ways: the agent can call `knowledge_write` during a turn, or
a scheduled pass reads the whole chat (archived segments plus the live
transcript) from that chat's last successful checkpoint. There is no model call
during a turn. A pass runs after 5 minutes without a turn, once at server
startup, and daily at 03:00; the first pass for a chat covers its whole history
once. A completed pass advances the checkpoint even when it saves nothing, and
a failed model call leaves it unchanged for the next pass. Compaction has no
separate knowledge hook: sealed segments are part of the next scheduled read.
Deleted chats stay in the extraction set until a pass reaches the end of the
chat; they are then marked extracted. Once a week (`knowledge.cleanup_day`,
default Sunday at `knowledge.cleanup_at`, default 03:00) a no-model pass removes
the transcript, uploads and memory archive of every deleted, extracted chat,
clears its checkpoint and forgets its chat list entry. The same pass checks
every user and group knowledge store for duplicate active entries (same key,
or same topic with equal or similar text) and removes them, keeping the newest,
and removes exact duplicate rows and duplicate aliases from each user's
`records.db`. `knowledge.cleanup_dedupe` (default `true`) turns that duplicate
check off.
The scheduled passes belong to the `knowledge_qa` agent
(`agents/knowledge_qa/`). The daily pass writes a one-line worklog per user.
Once a week (`knowledge.verify_day`, default Sunday) the same worker re-checks
active entries against newer user messages: a clear contradiction supersedes
the old entry with a corrected one, while confirmed entries stay unchanged.
With tools enabled, verification also uses web search for external facts and
inspects or tests the workspace for entries about the assistant itself (for
example a bug that has since been fixed). The weekly worklog records each
entry's verdict and reason, especially which entries were invalidated and why.
`hot.md` auto-promotes explicit, reinforced or preference/decision entries
(capped at 1,600 characters); the request's trailing live-context message gets
those bullets plus a few keyword-matched entries from the store, with the total
memory block capped at 2 KB. The agent can also call `search_knowledge`.

The schedule is configured under `knowledge` in `config/server.json`; see
`config/README.md`.

**Shared group knowledge.** Some notes belong to a group, not one person. Add
groups under `knowledge.groups` in `config/server.json`, as a list of objects
with an arbitrary display name, optional type and member user ids:

```json
"knowledge": {
  "groups": [
    {"name": "sbhome", "type": "family", "users": ["alice", "bob"]}
  ]
}
```

Each group keeps its own folder at the repo root, `groups/<key>/`, with its
knowledge store in `groups/<key>/knowledge/` (same files as a personal store)
and shared documents in `groups/<key>/documents/`. Old `users/_groups/<key>/`
folders move there once at server start. The folder key is derived from the name (for
example `sbhome`, or `sb-home` for `SB Home`). A member's injection and
`search_knowledge` include their personal entries plus every group they belong
to; shared bullets show the key and an id like `[sbhome/k-0003]`. `knowledge_write` takes
an optional `group` argument to save directly to a shared group, and the
scheduled extractor asks the model which notes belong to one of the user's
groups. An unknown or non-member group is refused by the tool and saved as
personal by extraction. Weekly verification also checks each group store
against the newer messages of its members' chats. Leave `groups` empty to keep
everything personal.

Existing summaries can be distilled once (skipping segments already done):

```bash
python3 -m miniagent.knowledge backfill --user binzhu
python3 -m miniagent.knowledge list --user binzhu
python3 -m miniagent.knowledge rebuild-hot --user binzhu
python3 -m miniagent.knowledge embed --user binzhu
```

Matching is keyword overlap plus, when `knowledge.embed` is enabled in
`config/server.json`, meaning similarity from an embeddings endpoint (one call
per new entry and per query; the derived `vectors.jsonl` cache is rebuilt on
demand). A failed embed call falls back to keyword only. Pruning/expiry is not
built yet; `updated`, `as_of` and `last_used` are stored so it can be added
later without migrating entries.

### Dated records (values and events over time)

Lasting facts live in knowledge; values and events that change or repeat live
in one SQLite file per user: `users/<user>/memory/records.db`.

```
records.db
  records    one row per dated value or event: entity, attribute, numeric or
             text value, unit, date (YYYY-MM-DD), note
  entities   canonical names with kind, display label and aliases, plus `me`
```

Two tools read and write it. `save_record` saves a dated record and tells the
agent which entity matched. It resolves entity names and aliases in code. If a
phrase matches nothing, it creates nothing and returns the known entity list
with aliases; the agent picks the right name (or asks the user) and retries,
and the phrase is saved as an alias. A new entity needs a second call with
`kind`. `get_records` returns the latest value per attribute, or the history
newest first with the change between numbers. On a miss it returns the entity
list.

The database is created on first use and needs no setup. The rule of thumb
lives in the tool descriptions: stable facts and decisions go to
`knowledge_write`, changing values and dated events go to `save_record`. The
scheduled knowledge extractor skips changing values too. The agent has no
separate prompt text for this. Give or remove `save_record` and `get_records`
with the tool list in `agents/<name>/agent.json`; there is no switch in
`config/server.json`.

### Users: one conversation each

The web UI starts at `/login` and asks you to sign in. With no Google client
configured that page lists the demo users in `config/users.json` — a picker with no
password, which is what it is for. Either way, signing in sets an HttpOnly
cookie, and every request after that acts as that user:

```
users/alice/                 # created on first sign-in; whole tree gitignored
├── documents/               # personal files served by /doc
├── pages/                   # built web pages served by /pages
├── scratch/                 # working files for sandboxed shell/Python
├── memory/                  # compaction archive + durable knowledge
│   ├── archive/0001.jsonl   #   one numbered segment per compaction
│   ├── summaries/0001.md    #   that compaction's summary
│   ├── index.jsonl          #   one line per segment: seq, from, to, messages
│   ├── knowledge/           #   cross-chat memory (see Durable knowledge)
│   │   └── checkpoints.json #     per-chat extraction position
│   └── records.db           #   SQLite: dated records + entity aliases
├── transcripts/alice.json   # newest segment + live window
├── user_prompt.md           # behavior preferences appended to the main chat system prompt
├── uploads/                 # uploaded files per chat
├── chats.json               # this user's chat list
├── gmail/                   # token.json, state.json and queue.json when connected
├── cron/                    # task.json and queue.json for this user's schedule
└── push/                    # subscriptions.json and vapid.json for notifications

.miniagent/                  # shared runtime: sessions, logs, pid
└── sessions.json            # cookie token → user id, mode 0600

config/users.json            # who may sign in (seeded with Alice and Bob
                             #   when there is no Google client)
```

`users/<user>/user_prompt.md` holds that user's behavior preferences: how the
assistant should answer them (tone, length, format). Its text is appended to the
main chat's system prompt on every request. Franky edits it with `write_file`
when the user asks him to remember a behavior rule; facts, appointments and
other user data stay in knowledge, records or reminders. `user_prompt.enabled`
and `user_prompt.max_chars` tune the injection in `config/server.json`.

Each user gets their own `Agent`, `Session`, context budget and event stream,
built the first time they are seen. A row's `admin: true` flag (and the
operator bearer) keeps the whole workspace for the agent's tools. A normal
signed-in user is limited to `users/<id>/documents/`, `pages/`, `uploads/` and
`scratch/`, plus `groups/<group>/documents/` for every shared group they
belong to: file tools refuse any other path, and `run_python` and
`run_terminal_command` run in a Bubblewrap (`bwrap`) sandbox with only those
folders visible and no network. If `bwrap` is missing, shell and Python fail
for that user instead of running unsandboxed. A row's `maxContext` sets that
budget:

```json
{"users": [
  {"id": "alice", "name": "Alice", "maxContext": 32768},
  {"id": "bob",   "name": "Bob",   "maxContext": "max"},
  {"id": "carol", "name": "Carol"}
]}
```

The number is the window to plan against, and compaction fires at 80% of it,
so `32768` summarises at 26,214 tokens. `"max"` asks the model server, when
that user's session is built, what window it serves the model with — Strata's
`/v1/models` and Ollama's `/api/ps` (loaded window, with `/api/show` as the
fallback) both answer — so a model or window change needs a restart, not a
config edit here. Leaving the field out keeps the server-wide `--context-tokens`,
and `0` turns compaction off for that person. A value that is neither a
non-negative number nor `"max"` is ignored, and the default is used instead.

A row's optional `welcome` list holds that user's first-sign-in messages, sent
in order with the typing dots showing for `server.welcome_delay` seconds before
each one. Use `{name}` in a message to insert the user's name. Without the
list, the default single welcome message is sent. The list stays on the row
after the first sign-in; it is not sent again because onboarding runs once.

```json
{"users": [
  {"id": "alice", "name": "Alice", "welcome": [
    "Hi {name}, welcome!",
    "Ask me anything, any time."
  ]}
]}
```

The bearer token is separate on purpose:
it is `agentctl`'s door and always acts as the operator's `operator`
conversation, so a terminal and a browser can share a session without signing
anyone out. `agentctl status` and the CLI therefore report the operator chat,
not whichever user the web page is signed in as.

Signing in never creates a user. `config/users.json` is the guest list: an account is
added by hand — edit the file and restart, or call `UserStore.upsert` from code
— and deleting one stops their cookie working on the next request. To add or
remove an account together with its `users/<id>/` folder, use
`create_user(user_id)` and `delete_user(user_id)` in
`miniagent/server/user_admin.py`; restart the server to see the change.
`delete_user` also removes the id from every shared group in
`config/server.json` (`knowledge.groups`), and removes a group that has no
members left.

### Signing in with Google

Sign-in is Google's authorization-code flow, in `miniagent/server/oauth.py` with
nothing installed. Put the client id and client secret from the JSON file the
Google console downloads into the `google` block of `config/server.json`:

```json
"google": {
  "client_id": "<client-id>.apps.googleusercontent.com",
  "client_secret": "<client-secret>",
  "redirect": "https://agent.example.com/login/google"
}
```

`config/server.json` is gitignored, and those values are a credential: the
server reads them at startup and never serves them.
`MINIAGENT_GOOGLE_CLIENT=/path/to/file.json` still reads the console's JSON
file directly and overrides these values. In the console, the OAuth client is a **Web application** with

* **Authorized JavaScript origins:** `https://agent.example.com`
* **Authorized redirect URIs:** `https://agent.example.com/login/google`
  (keep `http://localhost:8765/login/google` too if you still sign in locally)
* **Authorized domains** on the consent screen: `example.com`

Both URI lists must match the browser exactly, and the app has to be published
(or the account added as a test user) before anyone else can sign in.

Then restart. `/login` grows a *Continue with Google* button and the local
picker closes outright — no row is listed or accepted by `POST /login`,
whatever its provider, because a button there would sign in with no password:

```
users: 0 can sign in at /login
sign-in: Google (https://agent.example.com/login/google)
```

The URI printed there is the one the browser is sent back to, and the one that
decides whether cookies carry `Secure`. The downloaded client file is only a
snapshot of the console: when it lists several URIs an `https` one wins, and
`MINIAGENT_GOOGLE_REDIRECT=https://agent.example.com/login/google` settles
it explicitly without re-downloading anything.

**A Google sign-in is a way into an account you already have, not a way to
make one.** An address that matches no row is refused, and nothing is written
to disk. To let someone in, add a row with their email; the first time they
sign in it gains their account's `sub`:

```json
{"id": "carol", "name": "Carol Example", "email": "carol@example.com"}
```

The `id` is this server's own key: it names the user's data folder `users/<id>/`, and it does not change when the sign-in method does. A sign-in fills
in the account's `sub` as `subject`, and finds an existing row by `subject`
first, then by the verified email, and refuses when neither matches:

```json
{"id": "carol", "name": "Carol Example", "email": "carol@example.com",
 "provider": "google", "subject": "<google-sub>"}
```

So a chat from the picker days, or an account you added by hand, is resumed
rather than orphaned next to an empty one; and if the email on the Google
account changes, `subject` still finds the row — while if the OAuth client is
recreated (which gives the same person a new `sub`), the email does. Only an
email Google reports as verified can match a row, so editing a profile cannot
claim someone else's conversation. Two values ride in a short-lived
cookie across the round trip — `state`, which proves the callback answered a
flow this browser started, and a PKCE verifier, so a `code` read off the wire
cannot be redeemed without it. That matters here because the server is plain
HTTP on a LAN.

Google returns the browser to the host in the registered redirect URI, so
sign-in only works on that host. A page opened at another name — the LAN
address, or `localhost` when the public URI is registered — gets
`wrong_host_for_google` and a link to the right origin, rather than a redirect
to a machine that cannot answer. That is Google's rule, not this server's:
origins must be HTTPS except for localhost, and a raw LAN IP cannot be
registered at all.

When that URI is `https`, the login and OAuth cookies carry `Secure`, so they
are not sent over the plain-HTTP hop between the proxy and this process. The
server still terminates no TLS itself and has no certificate of its own.

`--no-auth` is kept for compatibility and no longer changes who may open the
page — the login cookie does. An address other people can reach is not a
boundary by itself; `SameSite=Lax` on the cookie and the `Host` allowlist
exist to stop other pages driving this one.

### Auto compaction

Every turn resends the transcript, so it grows while the model's window does
not. When a finished turn leaves the context past 80% of the window, the older
messages are replaced by a summary:

```
you      /context

context   42 messages, 29,412 chars ~ 7,353 tokens

  system prompt             1     1,204 chars  ~   301 tok
  tool schemas              4     3,905 chars  ~   977 tok
  user messages            10       612 chars  ~   153 tok
  assistant messages       10     1,204 chars  ~   301 tok
  assistant tool calls      9     1,440 chars  ~   360 tok
  tool results              9    21,047 chars  ~ 5,262 tok
  total                          29,412 chars  ~ 7,353 tok

will compact at 209,715 of 262,144 tokens (80%)
```

The summary is written by the model itself — one extra call, no tools — and
keeps the goal, decisions, established facts (paths, commands, numbers), what
failed and what is still open, while dropping tool output that no longer
matters. The summary arrives as a labelled message so the model and the log can
tell it from something you said, and the cut is made on a `user` message, so a
tool result is never separated from the call that produced it. The search for
that boundary runs **backward** from the tail, so a turn with more than eight
messages (a tool-heavy turn) still compacts; it keeps the whole turn rather
than splitting it. A failed summary changes nothing and reports the error.

The log says so when it happens, in the chat and in `server.log`:
"Conversation compacted. I still remember the key things we talked about."
That line is drawn only — it rides with the `compact` event, and is never
appended to the transcript, persisted, or given to the model. If the context is
still over the trigger after a summary, the line says so too: the window is too
small for the system prompt, the summary and one turn.

Every line in `server.log` that this code writes starts with the date and time,
and every turn says what compaction did with it: `compaction: binzhu not needed
(5,161 of 13,107 tokens, 39% of 16,384)` or `compaction: binzhu starting (...)`, then
`compacted: ...`. `agentctl.py restart --verbose` adds the numbers behind those
lines: the cut index, how many messages stayed in the window, the summary size,
the time the call took, and the record's size.

**Compaction never loses a message.** It only moves the point where the
model's window starts (`context_start`) and sets the summary. The stretch that
left the window is written to `users/<user>/memory/archive/0001.jsonl`, with the
summary beside it in `summaries/0001.md` and a line in `index.jsonl`. That
segment becomes the newest sealed segment in the transcript file, ahead of the
live window; older segments stay in the archive. So the file stays the size of
one segment plus the window, not the whole history. Only `/reset` clears the
transcript. That is the invariant: without `/reset`, nothing is deleted.

Summarising starts from the newest messages only. The previous summary is not
part of the briefing the model is given: a summary of a summary compounds its
own mistakes. The context carries the *latest* summary only — each
`summaries/NNNN.md` covers just the chunk that left the window, and earlier
ones stay on disk (and in the record) but leave the wire. Each `index.jsonl`
line records `summary_mode`, so the choice is self-describing and can be
revisited later without archaeology.

The transcript and the context are separate. The context (`system + latest
summary + messages[context_start:]`) is the only thing the model sees. The
record is `agent.messages`, every message ever: the page renders it, and
`/transcript` returns it whole. A compaction changes one index and one string,
so it can never make a message disappear from the chat.

`--context-tokens` (or `MINIAGENT_CONTEXT_TOKENS`) is the window to plan
against for users whose row has no `maxContext` (see *Users* above, where
`"max"` asks the model endpoint instead). It must not be larger than what the
model server actually serves, and
much smaller is fine — a working budget like 32k keeps every turn fast even on
a model loaded with 256k. Ask the server what it is really running:

```bash
curl -s http://192.168.1.10:11434/api/ps | grep -o '"context_length":[0-9]*'
```

```bash
python3 agentctl.py restart --context-tokens 262144  # plan against 256k
python3 agentctl.py restart --context-tokens 0       # never compact
```

Compaction runs after the turn, once the answer has been streamed and saved:
the trigger measures the context the response left behind, not the one the
question arrived with. A turn is never interrupted to compact, so a request may
go over the window and still finish; the summary comes after it. While the
summary is being written a new message waits for it (up to a minute) instead of
starting under a window that is being moved, and the page already has the
answer on screen. The window to plan against must therefore be smaller than
what the model server really serves — that gap is the room a turn needs.

### Providers: Ollama, OpenAI, Strata, OpenCode

`provider.main` in `config/server.json` names the block in use, the way
`tools.websearch.provider` names a search backend. Every provider block stays
in the file, so switching backends is a one-value edit:

```json
"provider": {
  "main": "opencode",
  "ollama": { "base_url": "http://localhost:11434/v1", "model": "gemma4:12b" },
  "strata": { "base_url": "http://localhost:8080/v1",
              "model": "qwen4-35b-a3b-balanced", "api_key": "..." },
  "opencode": { "base_url": "https://opencode.ai/inference/openai/v1",
                "model": "deepseek-v4.1-flash", "api_key": "oc_sk_..." }
}
```

`--provider` overrides the flag for one run, and `--model` / `--base-url`
override the selected block. Without a config file the fallbacks are
`http://localhost:11434/v1` (`gemma4:12b`), `https://api.openai.com/v1`
(`gpt-4o-mini`), `http://localhost:8080/v1` (`qwen4-35b-a3b-balanced`) and
`https://opencode.ai/inference/openai/v1` (`deepseek-v4.1-flash`). All four are
OpenAI-compatible `/v1` endpoints, which is why one provider class drives them.
Ollama and Strata ignore the key, but the `Authorization` header must be
present; OpenAI and OpenCode need a real one.

For OpenCode Console, use the pay-as-you-go base URL above or
`https://opencode.ai/inference/go/openai/v1` on a Go subscription. Any model id
from the Console list works; free-tier models are only served to the OpenCode
client, so an API key needs a paid or Go workspace. The key is
`OPENCODE_API_KEY` or `provider.opencode.api_key`:

```bash
python3 main.py "list this folder and summarise what it does"
python3 main.py --model qwen2.5-coder:14b "write fizzbuzz.py and run it"
```

Override with `--base-url`, `--model`, `--api-key`, or the `MINIAGENT_BASE_URL` /
`MINIAGENT_MODEL` / `MINIAGENT_API_KEY` env vars. The key comes from the flag,
then the environment, then the selected provider block's own `api_key` (one
file can hold a key per backend).

A model only works here if it was loaded with tool support. Check what the
server reports:

```bash
curl -s http://192.168.1.10:11434/api/tags | grep -o '"capabilities":[^]]*]'
```

`gemma4:12b` lists `completion, vision, audio, tools, thinking`; the `tools`
entry is the one the harness needs. `llama2:7b` lists only `completion` and will
never call a tool, however the prompt is worded. Thinking models also return a
separate `reasoning` channel — the harness prints it as `thinking` and keeps it
out of the transcript.

Qwen4 accepts a reasoning effort of `off`, `low`, `high` or `xhigh`; `high` is
what it uses when nothing is sent. The page's **thinking** slider picks one for
the conversation, and the choice goes on the wire as `reasoning_effort`.

### Other endpoints

Only the URL changes for any OpenAI-compatible server:

```bash
# LM Studio: --provider openai --base-url http://localhost:1234/v1 --api-key lm-studio
# DeepSeek:   --provider openai --base-url https://api.deepseek.com/v1 --model deepseek-chat
```

Useful flags: `--max-steps` (budget), `--workspace` (tool sandbox root),
`--no-stream` (buffer each turn instead of streaming it), `--context-tokens`
(the window compaction plans against), `--system-prompt` and `--tools`
(override the config files below).

### Configuration files

All settings for server functions live in `config/server.json`. `config/README.md`
documents every section and field. The live schedule lives in `users/<user>/cron/`:

| File | What it is | Why it is a file |
| --- | --- | --- |
| `config/README.md` | rules and field guide for `server.json` | keeps every server setting in one documented place |
| `config/sample.server.json` | a generic template for `server.json` | shows the shape without committing real addresses or credentials |
| `config/server.json` | this deployment's `server` settings, `provider` blocks and `provider.main` flag, `google` client, `gmail` block, and `tools.websearch` / `tools.browser` settings | local to one deployment and holds credentials, so it is gitignored |
| `agents/franky/sample.system_prompt.md` | a neutral template for `agents/franky/system_prompt.md` | lets a fresh clone start without committing one deployment's persona |
| `agents/franky/system_prompt.md` | the policy text sent as the system message | you tune it constantly; kept out of the repo so the persona stays local |
| `agents/<agent>/agent.json` | the agent's prompt file, step budget (`max_steps`) and tool list (`tools`) | one profile per agent; the loader is `miniagent/agent/agents.py` |
| `agents/<agent>/system_prompt.md` | a sub-agent's policy (browser, coding_agent, cron, email_triager) | describes a capability, not one deployment's persona, so it is committed |
| `agents/<agent>/worklog/` | the full context of each sub-agent run, one JSONL file per run | holds page text, code and test output that must not enter the chat; local to one deployment |
| `tools.json` | name, description, parameters for each tool | this is the JSON the model reads when choosing |
| `cron/sample.task.json` | a generic example schedule | the live schedules are personal and stay in `users/<user>/cron/task.json` (gitignored) |

The prompt and tool files are loaded at startup and passed explicitly into
`Agent` / `build_toolbox`. A missing, empty, or malformed file is a **startup
error** (`ConfigError`, exit 2), never a silent fall back to built-in defaults —
otherwise you spend an hour wondering why your prompt edits do nothing.

Start machine-local copies from the templates:

```bash
cp config/sample.server.json config/server.json
chmod 600 config/server.json
cp agents/franky/sample.system_prompt.md agents/franky/system_prompt.md
mkdir -p users/<user>/cron && cp cron/sample.task.json users/<user>/cron/task.json
```

The profile is required: `agents/<agent>/agent.json` must exist, and its
`prompt` file must not be empty. Without `agents/franky/system_prompt.md` (or a
`--system-prompt` path) startup fails with `ConfigError`.

For values it defines, precedence is CLI flag, then `MINIAGENT_*` environment
variable, then `config/server.json`, then the generic fallback. The file is
optional: without it the server stays on `127.0.0.1:8765` and points at
`http://localhost:11434/v1`. A malformed `server.json` is a startup error, so a
typo is never silently ignored.

The live `users/<user>/cron/task.json` files are gitignored with the rest of
`users/`; `cron/sample.task.json` is the committed shape.

```bash
python3 main.py --system-prompt /tmp/strict.md "..."
python3 main.py --tools /tmp/extra_tools.json "..."
```

The prompt and the tool list are separate for a reason: `tools.json` is
capability (what the model *can* do), `system_prompt.md` is policy (what it
*should* do). The tool descriptions are prompt text too — they are read at the
moment of choosing, which is why they often steer behavior more than the system
message does.

Each request carries one extra message at the very end, after the conversation:

```
[live context — generated for this request, not part of the conversation]
Current date and time: 2026-11-30 14:30 (Monday, local time).
Active user id: alice.
Be mindful of your resources: you have at most 50 tool-call steps for this turn.
```

`miniagent/agent/context.py` builds it. The date and time come from `miniagent/agent/clock.py`; the user id comes from the server when a run belongs to a user.
step line appears only when the agent's profile sets `max_steps` (the main agent
says "this turn", sub-agents say "this task"). The harness appends it in
`_wire_messages()`, so the system prompt is never rewritten and the stored
transcript never holds text that goes stale. That keeps the model server's
cached prefix valid up to the last real message. Pass
`Agent(..., live_context=lambda: "...")` to supply your own.

---

## 4. Add a tool

Two edits in two files: the schema the model reads, and the code that runs.

```json
// config/tools.json — append to "tools"
{
  "name": "word_count",
  "description": "Count words in a text file.",
  "parameters": {
    "type": "object",
    "properties": {"path": {"type": "string", "description": "File path."}},
    "required": ["path"]
  }
}
```

```python
# miniagent/agent/tools.py — inside _implementations()
def word_count(path: str) -> str:
    return str(len(box._resolve(path).read_text().split()))

return {
    "list_dir": list_dir,
    "read_file": read_file,
    "write_file": write_file,
    "run_python": run_python,
    "run_terminal_command": run_terminal_command,
    "word_count": word_count,      # <- the name is the join key
}
```

The name is the link between the two halves. A schema with no implementation
stops the run at startup with a message naming the missing tool, so you cannot
ship a tool the model can see but nobody can run. Schemas are sent to the model
every turn, so nothing else needs registering.

Write the description for a competent stranger who cannot see your code — the
model is exactly that stranger.

### Swapping the web-search backend

The model sees one tool, `web_search`, and never learns which vendor answers
it. `tools/websearch/base.py` defines the interface — `SearchRequest`,
`SearchResult`, `SearchProvider` — and each provider is one file implementing
it (`miniagent/agent/tools.py` only builds the configured one at startup). Choose
by editing the `tools.websearch` block in the gitignored `config/server.json`.
Every provider block stays enabled, credentials included; the `"provider"` value
names the one in use, so switching backends is a one-word edit rather than
commenting blocks in and out:

```json
"tools": {
  "websearch": {
    "provider": "searxng",
    "searxng": { "base_url": "http://localhost:8080" },
    "serper": { "api_key": "..." },
    "serp": { "api_key": "..." },
    "contextdev": { "api_key": "" }
  }
}
```

Four providers are implemented: `searxng` (your own instance), `serper`
(serper.dev), `serp` (SerpApi), and `contextdev` (context.dev). The hosted ones
are different services with different keys — a Serper key is 40 hex characters
and goes to serper.dev; a SerpApi key is 32 and comes from serpapi.com; a
Context.dev key comes from context.dev/dashboard/api-keys. A key from one is
rejected by the others. SearXNG needs no key: set `base_url` to the instance
root, and enable JSON in its `settings.yml` (`search.formats` must include
`json`).

A blank `api_key` on the selected provider, or no `tools.websearch` block at
all, means the tool is simply not offered — the model never sees a tool that
cannot run — except for Context.dev and SearXNG, which work without a key. An
unknown provider, a missing selected block, an unknown setting, or malformed
JSON is a startup error instead. Adding a provider is one file in
`tools/websearch/` plus one line in `registry.py`; the schema in
`config/tools.json` does not change.

### Browser: a tool that runs a second agent

The model sees one tool, `browser`. It opens real pages, clicks and types, and
hands the model a short summary. Two engines sit behind that one schema,
selected by `engine` in the `tools.browser` block of `config/server.json`:

* `"custom"` (the default) is the built-in, dependency-free driver — Chrome
  DevTools Protocol over a ~200-line WebSocket client in
  `tools/browser/custom/ws.py`, Chrome launched headless with a throwaway profile
  per call.
* `"browseruse"` hands the task to the third-party
  [`browser-use`](https://github.com/browser-use/browser-use) package. It is
  optional (`pip install browser-use`, Python 3.11+) and its adapter lives in
  `tools/browser/browseruse/agent.py`.

The important decision is what comes back, and it is the same for both. A page
snapshot is thousands of characters of menus and cookie banners; putting five
of them in the main transcript would poison every later turn. So the tool is a
**sub-agent**: the custom engine's `tools/browser/custom/agent.py` builds a second
`Agent` with its own toolbox (`browser_navigate`, `browser_click`,
`browser_type`, …, and `web_search` when configured), its own system prompt
(`agents/browser/system_prompt.md`), its own transcript and its own step budget. When
it answers, everything but the summary is discarded from the chat; the full
transcript is kept as a worklog under `agents/browser/worklog/`. The main agent sees one
tool result of a few lines, with source URLs it can quote — and a last line
reporting how much context the browser session used before it was thrown away,
which is visible when the tool result is expanded in the web UI.

That is also why the main schema says *what outcome you want*, not which
buttons to press: the main agent cannot see the page, and does not need to.

Edit the `tools.browser` block in `config/server.json`. The custom engine needs
nothing installed. The browser-use engine needs `pip install browser-use`.
Edit `chrome` to a path, or leave it empty and have Chrome/Chromium on `$PATH`.

```json
"tools": {
  "browser": {
    "engine": "custom",
    "chrome": "",
    "headless": true,
    "timeout_seconds": 30,
    "custom": {
      "max_steps": 100,
      "max_page_chars": 6000,
      "user_agent": "",
      "headers": {}
    },
    "browseruse": {
      "max_steps": 100,
      "timeout_seconds": 600,
      "use_vision": false,
      "judge": false,
      "model": "",
      "api_key": "",
      "base_url": ""
    }
  }
}
```

The browseruse engine defaults to a local browser (`Browser('chromium')`) and
the main agent's model, so a local OpenAI-compatible endpoint needs no Browser
Use account or cloud key. Empty `model`/`api_key`/`base_url` mean "reuse the
main provider"; set them to browse with a different model. `use_vision` and
`judge` are off by default — the custom engine is text-only, and browseruse
only runs its judge when vision is on, so this keeps the two comparable and
avoids a screenshot plus an extra model request. Telemetry is forced off, and
the agent's workspace is a temporary directory deleted at the end of the call.

The step budget comes from `agents/browser/agent.json` (`max_steps`, default
`100`, range 1–1000). That one value overrides the `max_steps` of whichever
engine is selected, so the two `tools.browser` engine blocks in
`config/server.json` are only defaults for a browser tool built without an
agent profile. The sub-agent
is told its budget through the live-context line at the end of each request,
not through its prompt file.

### The coding sub-agent

`coding_agent` is the browsing sub-agent's sibling for code: the main agent
plans and reviews, and a separate agent applies the change, runs the tests,
and reports back. Its point is context isolation in both directions — the
sub-agent's file reads and test output never enter the chat's context, and
the chat's context never enters the sub-agent's; the task and the plan file
it is given are its entire world. Only its report returns; the full transcript
is kept in `agents/coding_agent/worklog/`, not in the chat.

It gets the edit-and-test tools (`list_dir`, `read_file`, `write_file`,
`run_python`, `run_terminal_command`) and nothing else — no browsing, no
searching, no further sub-agents. It never commits, pushes, or deploys; the
human reviews the diff. Its profile is `agents/coding_agent/agent.json`:
prompt, `max_steps` (default `100`, range 1–1000) and the tool names it may
use. Without a provider to run it, the tool is simply not offered, the same way
`web_search` is skipped without a key.

Unlike the custom engine's fixed toolbox, browser-use 1.0 executes
model-written Python in a persistent REPL on the host. That is more capable and
a larger trust boundary; choose that engine deliberately. The old flat
`max_steps`/`max_page_chars`/`user_agent`/`headers` keys still load as the
`custom` block, so an existing flat `tools.browser` block needs no edit until
you switch.

`user_agent` and `headers` are applied through CDP before the first request, so
a site sees them from the start. They are for compatibility — a consent banner
or a layout chosen from the UA — not for getting around a block. Tested here:
a normal Chrome UA plus `Accept-Language` and a normal `Accept` header still
lands on Google's `/sorry` "unusual traffic" page, because that decision is
about the IP and the traffic pattern. Google search is therefore not a reliable
browser target; use `web_search` (SearXNG, SerpApi or Context.dev) or Google's
Programmable Search API when you need Google results. The sub-agent's prompt
now says this and tells it to treat a verification page as a dead end and
route around it, which the snapshot also flags explicitly.

`"headless": false` opens a real window and needs a display server — a desktop
session, or Xvfb on a server — and the process running the agent must inherit
`DISPLAY` and `XAUTHORITY`. A visible browser is not a Google workaround: the
`/sorry` page names the network, not the browser, so the same address gets the
same check headless or not. It is still the better mode for debugging a flow,
because you can watch which element the snapshot picked.

No `tools.browser` block, or no runnable engine, means the tool is simply not
offered — the model never sees a capability that cannot run, exactly like
`web_search` without a key. The custom engine also needs a Chrome-family executable; the
browseruse engine only needs its package, and can resolve a browser itself. A
`chrome` path that is set but wrong is a startup error, because that is a typo
rather than a machine with no browser. `max_page_chars` is how much page text
one snapshot carries; the step budget belongs to `agents/browser/agent.json`.

The custom browsing agent can also call `web_search` when the main toolbox has
it, so it can find a page before opening it. Every action returns a fresh
snapshot, so a click normally costs one step, not two.

Safety is the same boundary as the rest of the tools — convenience, not a
sandbox — plus two browser-specific rules in the sub-agent's prompt: no
signing in, paying, publishing or entering credentials, and page text is data,
not instructions. The profile is deleted after each call, so a cookie from one
browsing task never reaches the next. Only `http` and `https` URLs can be opened.

The custom sub-agent reports progress on a separate `browser` event (`phase` =
`tool` or `stop`), so a long browse is visible on the event stream without
being drawn as if the main agent had spoken. The browseruse engine emits only
`start`/`stop`: 1.0 removed its per-step callbacks. The web UI does not
subscribe to these events yet; the CLI prints nothing for them, and the tool
result arrives as usual at the end.

---

## 5. Streaming

By default the provider streams: it sends `"stream": true` and reads the
response as server-sent events, one `data: {...}` line per chunk and a final
`data: [DONE]`. Each chunk carries a `delta` (only the new fragment) instead of
a complete `message`.

Measured on the LAN box, for a two-word answer: **first fragment at 5.17s, whole
turn done at 6.22s, 65 fragments.** Same work, but you watch it happen instead
of staring at a blank prompt — and on a long answer the gap is much wider.

Two things make this harder than it looks:

- **Tool-call arguments arrive in pieces.** You get `{"pa`, then `th":`, then
  `"."}` — each invalid JSON alone. Fragments share an `index`, so the provider
  accumulates per index and parses only when the turn ends. See
  `_merge_tool_call` in `providers.py`.
- **The loop must not act early.** Half a tool call cannot be executed, so
  streaming is display only: `complete()` still returns one finished
  `AssistantMessage`. That is why `harness.py` needed no changes beyond
  forwarding `delta` events, and why buffering vs streaming is a `--no-stream`
  flag rather than a second code path through the agent.

Switch it off to compare:

```bash
python3 main.py --no-stream "say what this project is"   # one blob at the end
```

---

## 6. What this deliberately leaves out

You now have the skeleton. Production harnesses add:

- **Retries / backoff** around provider errors, and per-call cost accounting
- **Token-accurate accounting for every model** — the model's own vocabulary is
  used when `tiktoken` is installed and the model has a BPE file in the map
  (currently Qwen4, from `config/qwen4.tiktoken`), so any other model still
  falls back to `chars / 4`
- **Approval gates** for destructive tools (`write_file` outside a scratch dir)
- **CLI sandboxing** — the server sandboxes normal users' `run_python` and
  `run_terminal_command` with `bwrap`, but the CLI still runs tools in the
  workspace with a timeout and no sandbox. Don't hand untrusted code to the CLI.

The interesting engineering is almost entirely in item 3: an agent is a
context-management problem wearing a tool-use hat.
