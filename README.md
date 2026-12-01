# miniagent — a small agent harness you can read in one sitting

A coding agent is not a model with superpowers. It is a **loop** that lets a
model ask for actions, plus a **harness** that performs them and decides when
to stop. This project is that loop, in about 1,000 lines of dependency-free
Python, with streaming over plain `http.client` and no SDKs.

```
miniagent/
├── providers.py     # the only code that talks to a model (OpenAI-compatible)
├── tools.py         # the agent's hands: Python implementations + dispatch
├── harness.py       # the loop, the message history, the guards
├── clock.py         # today's date, the one prompt line that moves on its own
├── config.py        # loads prompts and tool schemas from files
├── app.py           # flags → a runnable agent, shared by the CLI and the server
├── conversation.py  # a transcript and where it is kept (memory, or one JSON file)
├── compaction.py    # summarising history once it passes 80% of the window
├── events.py        # sequence numbers, replay ring, subscribers
├── lease.py         # who is allowed to drive a conversation
├── session.py       # the long-lived form of the pieces above
├── users.py         # the user list, and cookie logins that name one
├── server.py        # HTTP: commands, SSE, the web UI, sign-in
├── attachments/     # what a turn may carry besides text
│   ├── protocol.py  #   what a format is
│   ├── limits.py    #   byte, page and per-turn caps
│   ├── paged.py     #   the PDF/Office “text or pixels, per page” machine
│   ├── registry.py  #   the format table, and /capabilities
│   ├── store.py     #   ids, paths, caches — knows no format
│   └── formats/     #   one module per kind; dropping one in registers it
├── web/             # index.html, login.html, app.js, manifest, sw.js, icons/
config/
├── system_prompt.md   # the policy text sent as the system message
├── tools.json         # the schemas the model reads to choose a tool
main.py              # CLI: a conversation with the agent
agentctl.py          # start, stop and attach to the server
```

**Adding a file format is one file.** Create
`miniagent/attachments/formats/<kind>.py` exporting a `FORMATS` tuple; the
upload route, the store, `/file/<id>`, and the browser's picker, hints and
limits all read that table. There is no second list to update.

**Persistence is one file per conversation.** A `Conversation` takes a
`TranscriptStore`: the server passes `FileTranscriptStore`, which loads the
chat at startup and rewrites `.miniagent/transcripts/<chat>.json` at the end of
every turn — `default.json` for the operator, `<user>.json` for everyone else.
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

`restart` relaunches the server with the flags it was started with, so a
server on a LAN address stays there; any flag you pass overrides the remembered
one (`restart --now --port 9000`). Pass a flag only to change it — restarting
with no arguments is the same server, not `start`'s defaults.

Attaching is a separate, explicit command — closing that terminal leaves the
session running:

```bash
python3 agentctl.py attach                # connect this terminal
python3 agentctl.py serve                 # start if needed, then attach
```

`start` accepts the same flags as `main.py`, plus the web UI options
(`--host 10.20.30.170 --allow-host <name>`, see below). Running
`python3 -m miniagent.server` directly is the foreground form: it blocks the
terminal, and is meant for debugging the server itself.

### The icon on your phone

The page is a PWA: `web/manifest.webmanifest` plus `web/sw.js` and
`web/icons/` make it installable, and installed it opens without an address
bar. **iPhone/iPad:** open the URL in Safari, Share → *Add to Home Screen*.
**Android:** Chrome needs a secure context to offer *Install app*, so plain
`http://<lan-ip>:8765` will not do — put HTTPS in front of the server (a
Tailscale `serve` name, an SSH tunnel ending in TLS, or a reverse proxy with a
real certificate) and start the server with `--allow-host <that name>` so its
`Host` check accepts what the proxy forwards. The service worker caches only the shell, so
an installed app still needs the server running to talk to the agent.

### Temporary HTTPS for a phone

If there is no certificate yet and you want the icon today, `tools/tls-dev/` puts
a throwaway one in front of the server:

```
tools/tls-dev/gen.sh             # CA + cert in .miniagent/tls (gitignored)
tools/tls-dev/start.sh           # TLS on :8443, CA download on :8444
tools/tls-dev/stop.sh
```

Install the CA the second command prints on the phone (Settings → Security →
Encryption & credentials → Install a certificate → **CA certificate**), then open
the HTTPS URL: Chrome accepts it, so the PWA installs. The server stays plain
HTTP and knows nothing about TLS, and the front is a dumb pipe with no
authentication — it binds the LAN address only, so treat the agent behind it as
LAN-only until a real proxy is in place.

Nothing generated is committed: certs and keys live in `.miniagent/tls/`, and
`gen.sh` keeps an existing CA so a phone that already trusts it keeps working.
To remove the whole arrangement, run `stop.sh`, delete the directory, and revert
this section — no application code is involved.

### Checking the context budget

Every turn resends the whole transcript, so it grows, while the model's window
does not. `/context` shows what the next request would send:

```
you      /context

context   6 messages, 14,203 chars ~ 3,551 tokens (estimate)

  system prompt             1     1,204 chars  ~   301 tok
  tool schemas              4     3,905 chars  ~   977 tok
  user messages             3        86 chars  ~    22 tok
  assistant messages        2       640 chars  ~   160 tok
  assistant tool calls      2       112 chars  ~    28 tok
  tool results              2     8,256 chars  ~ 2,064 tok
  total                           14,203 chars  ~ 3,551 tok
```

The answer is local: no request is made, no tokens are spent, and it works with
the server down. Sizes are exact character counts; the token column is
`chars / 4`, because this harness has no tokenizer and the provider is
swappable — good enough to see *which* section is eating the window, not exact.
Tool results dominate most long sessions, so that is the row to watch.

### History that survives a restart

The server keeps one chat per user and writes each to
`.miniagent/transcripts/<user>.json` at the end of every turn (the operator's
is `default.json`) — a temporary file, then a rename, so a crash mid-write
leaves the previous transcript intact instead of a truncated one. Starting the
server again resumes them:

```
$ python3 agentctl.py restart
resumed: 42 messages from /…/.miniagent/transcripts/default.json
context: compacting at 6,553 of 8,192 tokens
```

`/reset` clears the chat and deletes the file. Only message text and attachment
*ids* are stored: the bytes stay in the upload store, which re-indexes them on
first use, so history costs kilobytes rather than megabytes of base64. Files a
restored transcript no longer names are deleted at startup.

A transcript is saved only after a turn **finished**, which is why a stored one
is always valid to send: no assistant message is left waiting for a tool result
that never arrived. Nothing is saved mid-turn, so a killed server loses at most
the turn it was running.

### Users: one conversation each

The web UI starts at `/login` and asks you to pick a user. There is no password
yet — the picker is a stand-in for Google OAuth. Choosing one sets an HttpOnly
cookie, and every request after that acts as that user:

```
.miniagent/
├── users.json               # who may sign in (seeded with Alice and Bob)
├── sessions.json            # cookie token → user id, mode 0600
├── transcripts/alice.json   # one conversation per user
└── uploads/alice/           # that conversation's files, unreachable from another
```

Each user gets their own `Agent`, `Session`, context budget and event stream,
built the first time they are seen. The bearer token is separate on purpose:
it is `agentctl`'s door and always acts as the operator's `default`
conversation, so a terminal and a browser can share a session without signing
anyone out. `agentctl status` and the CLI therefore report the operator chat,
not whichever user the web page is signed in as.

To add a user, edit `users.json` and restart the server (or call
`UserStore.upsert` from code); delete one and their cookie stops working on the
next request. The pieces an OAuth
callback needs are already there: `UserStore.upsert` records a provider
identity under a stable id, and `LoginStore.create` starts a session for it.
Replacing the picker with Google's redirect changes the login routes, not the
stores.

`--no-auth` is kept for compatibility and no longer changes who may open the
page — the login cookie does. There is still no TLS and no password, so an
address other people can reach is not a boundary; `SameSite=Lax` on the cookie
and the `Host` allowlist exist to stop other pages driving this one.

### Auto compaction

Every turn resends the transcript, so it grows while the model's window does
not. When the next request would pass 80% of the window, the older messages are
replaced by a summary before the turn starts:

```
you      /context

context   42 messages, 29,412 chars ~ 7,353 tokens (estimate)

  system prompt             1     1,204 chars  ~   301 tok
  tool schemas              4     3,905 chars  ~   977 tok
  user messages            10       612 chars  ~   153 tok
  assistant messages       10     1,204 chars  ~   301 tok
  assistant tool calls      9     1,440 chars  ~   360 tok
  tool results              9    21,047 chars  ~ 5,262 tok
  total                          29,412 chars  ~ 7,353 tok

compacted at 6,553 of 8,192 tokens (80%)
```

The summary is written by the model itself — one extra call, no tools — and
keeps the goal, decisions, established facts (paths, commands, numbers), what
failed and what is still open, while dropping tool output that no longer
matters. The last few exchanges stay verbatim, the summary arrives as a
labelled message so the model and the log can tell it from something you said,
and the tail is cut on a user message so a tool result is never separated from
the call that produced it. A failed summary leaves the transcript exactly as it
was and reports the error.

`--context-tokens` (or `MINIAGENT_CONTEXT_TOKENS`) is the window to plan
against. It must not be larger than what the model server actually serves, and
much smaller is fine — a working budget like 32k keeps every turn fast even on
a model loaded with 256k. Ask the server what it is really running:

```bash
curl -s http://10.20.30.99:11434/api/ps | grep -o '"context_length":[0-9]*'
```

```bash
python3 agentctl.py restart --context-tokens 32768   # plan against 32k
python3 agentctl.py restart --context-tokens 0       # never compact
```

Compaction runs at the start of a turn, under the turn lock: nothing is
mid-flight, the request about to be sent is the one that would have been too
big, and a transcript restored from disk is trimmed before it is sent again.

### Default: the Ollama box on the LAN

`--provider ollama` is the default and points at `http://10.20.30.99:11434/v1`
with model `gemma4:12b`. Ollama serves an OpenAI-compatible API under `/v1`,
which is why the same provider class drives it and OpenAI alike:

```bash
python3 main.py "list this folder and summarise what it does"
python3 main.py --model qwen2.5-coder:14b "write fizzbuzz.py and run it"
```

Override with `--base-url`, `--model`, `--api-key`, or the `MINIAGENT_BASE_URL` /
`MINIAGENT_MODEL` / `MINIAGENT_API_KEY` env vars. Ollama ignores the key, but the
`Authorization` header must be present.

A model only works here if it was loaded with tool support. Check what the
server reports:

```bash
curl -s http://10.20.30.99:11434/api/tags | grep -o '"capabilities":[^]]*]'
```

`gemma4:12b` lists `completion, vision, audio, tools, thinking`; the `tools`
entry is the one the harness needs. `llama2:7b` lists only `completion` and will
never call a tool, however the prompt is worded. Thinking models also return a
separate `reasoning` channel — the harness prints it as `thinking` and keeps it
out of the transcript.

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

Two things are configuration, not logic, and live in `config/`:

| File | What it is | Why it is a file |
| --- | --- | --- |
| `system_prompt.md` | the policy text sent as the system message | you tune it constantly; diffs should be readable |
| `tools.json` | name, description, parameters for each tool | this is the JSON the model reads when choosing |

Both are loaded at startup and passed explicitly into `Agent` / `build_toolbox`.
A missing, empty, or malformed file is a **startup error** (`ConfigError`, exit
2), never a silent fall back to built-in defaults — otherwise you spend an hour
wondering why your prompt edits do nothing.

```bash
python3 main.py --system-prompt /tmp/strict.md "..."
python3 main.py --tools /tmp/extra_tools.json "..."
```

The prompt and the tool list are separate for a reason: `tools.json` is
capability (what the model *can* do), `system_prompt.md` is policy (what it
*should* do). The tool descriptions are prompt text too — they are read at the
moment of choosing, which is why they often steer behavior more than the system
message does.

The harness appends one line of its own to the prompt it sends:

```
Current date: 2026-11-30 (Monday, local time).
```

The model has no clock, so without this every date question costs a tool call.
It is re-stamped before **every turn**, not once per process: the server session
is meant to outlive the terminal and therefore crosses midnight, and a
conversation that spans two days should not keep insisting on the first one.
Recomputing is a clock read, so there is no scheduler and nothing to repair —
which is also why `config/system_prompt.md` is never edited at runtime. The date
comes from `miniagent/clock.py`; pass `Agent(..., date_line=lambda: "...")` to
override it.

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
# tools.py — inside _implementations()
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
- **Token-accurate accounting** — the window here is estimated from characters,
  not counted with the model's tokenizer
- **Sub-agents** — a tool whose implementation is *another* `Agent.run(...)`
- **Approval gates** for destructive tools (`write_file` outside a scratch dir)
- **Real sandboxing** — `run_python` here runs in your workspace with a timeout,
  not in a container. Don't hand it untrusted models or untrusted code.

The interesting engineering is almost entirely in item 3: an agent is a
context-management problem wearing a tool-use hat.
