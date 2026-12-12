# Status Update — a phone app, Google sign-in, and jobs that fire on time

**Date:** 2026-12-01 23:25 PST
**Repo:** `~/diyAgentHarness` (branch `main`; at the time of writing this note and the
small sign-in-page fix in §2.10 were uncommitted — they are committed now)
**Status:** implemented and committed; compile and JS checks pass, and the
running server (`0.0.0.0:8765`, pid 101297) answers the Google routes. The
browser round trip was not repeated by me.
Previous note: `statusUpdate/2026-12-01T10-12-persistent-chat-and-auto-compaction.md`.

---

## 1. The trigger

After compaction and restart persistence, the same day grew into a list that
was mostly about *reaching* the agent and letting it speak first:

1. make the web UI installable on a phone;
2. give each person their own conversation instead of one shared chat;
3. replace the passwordless user picker with real sign-in;
4. let the agent send a message on a schedule;
5. give it weather, so "what's it like outside" is not a guess;
6. a switch to stop the small local model from thinking before every sentence.

Six commits followed the previous note: PWA + local TLS experiment (11:21,
11:27), weather (14:29), dummy login and per-user chats (15:03), cron and the
thinking switch (16:14), Google sign-in and retirement of the local CA (22:44).

---

## 2. Decisions

### 2.1 Installable first, accounts second

`manifest.webmanifest`, `sw.js` and `icons/` make the page a PWA; iOS needs the
`apple-mobile-web-app-*` meta tags because it ignores the manifest's `display`.
The service worker is served from the root so its scope is the whole site, and
it caches **the shell only**. `/events`, `/turn`, `/transcript`, `/upload`,
`/status`, `/image/<id>` and `/file/<id>` always go to the network: a cached
answer to a turn is a wrong answer, and an `EventSource` a worker answers from
disk never reconnects to the conversation.

Two small consequences were easy to miss:

- the page's CSP is `default-src 'none'`, and `manifest-src` does **not** fall
  back to `script-src`; without an explicit rule Chrome blocks the manifest and
  offers no install;
- the `Host` guard compares names as well as `host:port`, because a proxy
  forwards `Host` without the port this process bound. Names are what the guard
  is about — a rebinding page can only present a name of its own.

### 2.2 The local CA was a test rig, not a deployment

Chrome only offers *Install app* in a secure context, so testing the icon over
the LAN needed HTTPS. `tools/tls-dev/` minted a local CA and a leaf covering the
LAN IP, the hostname and an `sslip.io` name, then ran `socat` plus a CA download
server in front of the unchanged plain-HTTP server. Certificates stayed in
`.miniagent/tls` (gitignored) — a CA private key in a public repo could
impersonate any site the phone trusts.

Once SWAG (nginx + Let's Encrypt) terminated TLS for
`franky.binzhu1070.com`, the rig had done its job and was retired. The server
still terminates no TLS of its own: the registered Google redirect URI is the
one statement of how the browser sees it, and that scheme decides whether the
login and OAuth cookies carry `Secure`. The proxy has to preserve `Host` and
must not buffer `/events`; the README carries the nginx block and the
`X-Accel-Buffering: no` header the server now sends.

### 2.3 Weather: the tool owns the units

`weather` uses Open-Meteo (no key) for geocoding and forecast, with a
Zippopotam fallback for US ZIPs because Open-Meteo has no postal-code search.
It asks the API for the requested scale, labels every number with it, and
renders WMO condition codes into words — the model never converts a unit or
interprets a code. `days` is clamped to 1–7. The schema lives in
`config/tools.json` with the others; the API survey behind the choice is
`memory/web-access-2026-12-01.md`.

### 2.4 `users.json` is a guest list; the id is the key

A user **id** becomes a transcript filename and an uploads directory, so it is
validated strictly (`^[a-z0-9][a-z0-9_-]{0,63}$`) and may not be `default`,
which is the operator's conversation behind the bearer token. The local picker
is seeded with Alice and Bob only when no Google client is configured; with
Google present nothing is seeded, and `POST /login` refuses even if someone
posts a row by hand — a passwordless door into the agent is exactly what the
picker was for and what sign-in replaces.

`LoginStore` keeps opaque tokens in `.miniagent/sessions.json` (mode 0600,
temp file then rename), so restarting the server does not sign every phone out.
The cookie is `HttpOnly; SameSite=Lax`, plus `Secure` when the registered
redirect URI is HTTPS. Deleting a user is the revocation path: the next request
finds no row and is nobody. The bearer token stays separate on purpose — it is
`agentctl`'s door and always acts as the operator chat, so a terminal and a
browser can share a session without signing anyone out.

`ChatRegistry` builds one `Agent`, `Session`, compactor and uploads directory
per user on first sight. The agent is not shared: `Agent.messages` *is* the
conversation, and sharing it would share the transcript and the event bus.

### 2.5 Google: server-side code flow, and sign-in is not sign-up

The flow is the authorization-code grant with **PKCE (S256)** and a `state`
cookie (`Path=/login/google`, 10 minutes). The exchange happens on the server,
which is the only place the client secret is used; a browser-side flow (Google
Identity Services) would leave a credential in page storage. PKCE matters
because TLS ends at the proxy and the hop from there to this process is plain
HTTP on a LAN — a `code` read off that wire cannot be redeemed without the
verifier, which never leaves the browser. The profile comes from the OpenID
Connect `userinfo` endpoint over the same TLS connection rather than from
verifying an `id_token` JWT by hand.

The redirect URI is picked in one place and printed at startup: an explicit
`MINIAGENT_GOOGLE_REDIRECT` wins, otherwise an `https` URI in the downloaded
client file wins. Google matches it exactly, so `/login/google` on any other
host answers `400 wrong_host_for_google` with a link to the registered origin,
instead of bouncing the browser to a machine that cannot complete the flow.

The policy in `UserStore.resolve` is the important part: **an identity may enter
an account this server already has; it may not create one.** It tries Google's
`sub` first, then the email only when Google reports it verified, and refuses
when neither finds a row — nothing is written. The row's `id` stays the key, so
a conversation started with the old picker keeps its transcript and uploads
directory when the same person signs in with Google. The first sign-in records
`subject`, which then survives an email change; recreating the OAuth client
gives a new `sub`, and the verified email is the second way back.

### 2.6 Cron is window arithmetic, not a queue

A tick remembers the previous tick's instant, and a task fires when its clock
time falls inside `(last_tick, now]`. That is the same answer whether the tick
ran at 08:59, 09:00, or two minutes late, and nothing can fire twice. The loop
wakes every second so an interval edited in `task.json` takes effect without a
restart; the file is re-read by mtime and a broken one is logged once, while
the window still advances — fixing the file does not release a backlog.

Downtime is not replayed. On startup the previous tick is pulled forward to at
most one interval ago, so a restart neither double-fires nor dumps a pile of
"good morning" messages. At-most-once delivery is the whole design: a chat that
is mid-turn is skipped, never queued into, and a failed job sends nothing and
waits for its next chance.

The rule language is only a time and a weekday set (`"at": "17:00", "day":
"sat"`), with weekday typos rejected rather than silently meaning "every day".
That is enough for the two jobs in `cron/task.json`: a 09:00 good morning to
everyone, and a Saturday 17:00 project summary to `bin` — the latter reads the
newest file in this very folder.

### 2.7 A job is a separate agent, and its answer is a message

The scheduler does not use the chat agent. It has its own profile
(`config/cron_prompt.md`, no history, no streaming) and clears its messages
before every job, so one task cannot inherit another's tool results. Thinking
is off: a job is one instruction, and a reasoning pass on a small model is
latency and invention.

The result is appended to the recipient's conversation by `Session.say`, as an
assistant message with `stop_reason: "scheduled"`. It is not a turn: no user
message, no tool loop, and it is refused while a turn is running, because an
assistant message wedged between a tool call and its result is a transcript the
next request would be rejected for. The same `assistant`/`turn_end` events mean
an open page draws it like any other answer.

### 2.8 The thinking switch is binary and per conversation

`Agent.run` takes `reasoning_effort`; the provider puts the field on the wire
**only when set**, since a model without reasoning support may reject it.
`Session` holds the setting and exposes it as `GET/POST /reasoning`; the page's
`thinking: default / off` button toggles it. It is per conversation because it
changes how that chat answers, applies to the next turn (so it is allowed while
one is running), and is deliberately in memory only — a restart returns to the
model's own default rather than silently keeping someone's experiment.

### 2.9 The chat prompt left the repo

`config/system_prompt.md` was the tracked "coding assistant" policy. In the
weather commit it was deleted from the index and added to `.gitignore`; the
working copy is now a household-assistant persona ("Franky") that stays on this
machine. A personal prompt in a public repository is a privacy choice as much
as a maintenance one, though deleting the file does not remove it from earlier
history — it stops the file growing, not the past.

The cost is real and not yet handled: `build_agent` reads the prompt from disk
and refuses to start without it (configuration is never silently defaulted, by
design), so a fresh clone has no prompt at all. The README still lists the file
in its tree and describes it as "the policy text sent as the system message".

### 2.10 The sign-in page says nothing about the guest list

The Google page had two lines: "No accounts yet — add one to users.json and
restart" and "Only accounts already listed here can sign in." The first was
false — the page lists no rows by design, not because the list is empty — and
the second told a visitor the access policy. Both are gone. The page now
renders the app name, the one-line subtitle and the button; `.note:empty`
keeps the now-empty note paragraph from leaving its rule on the card. The local
demo picker keeps its note, because that mode exists to explain itself.

---

## 3. What changed

| File | Change |
|---|---|
| `miniagent/users.py` | **new.** `UserStore` (guest list, strict ids, seed only without Google), `LoginStore` (opaque 30-day tokens, 0600, atomic save), `COOKIE_NAME`, `DEMO_USERS`. Later: `resolve`/`by_subject`/`by_email`/`upsert` and `subject` on a row. |
| `miniagent/oauth.py` | **new.** Client-file loader with redirect selection, state/verifier helpers, `authorize_url`, `exchange`, `userinfo`, `identity`, one error type. |
| `miniagent/cron.py` | **new.** `Cron` ticker, interval parser, `when` parser, `crossed()` window rule, `describe`, state file, per-task delivery via `ChatRegistry`/`Session.say`. |
| `miniagent/server.py` | `ChatRegistry`/`Chat`, per-user agents and uploads, cookie identity (bearer = operator), `/login`, `/logout`, `/login/google` start + callback, `/reasoning`, sign-in and Host banners, cron startup, `--no-auth` downgraded to a warning, no TLS termination. |
| `miniagent/tools.py` | `weather` (Open-Meteo + Zippopotam, WMO codes, units, `_get_json`, `_num`). |
| `config/tools.json` | `weather` schema (location, days, units). |
| `config/system_prompt.md` | Deleted from tracking and added to `.gitignore`; the local copy is the household-assistant persona, not part of the repository. |
| `miniagent/session.py` | `reasoning_effort` passthrough, `say()` for scheduled replies, `set_reasoning_effort()`, busy/shutdown refusals. |
| `miniagent/harness.py` | `reasoning_effort` on `run()`, public `ensure_system_message()`. |
| `miniagent/providers.py` | optional `reasoning_effort` field on the request; `"none"` skips the reasoning pass on Ollama. |
| `miniagent/config.py` | `DEFAULT_CRON_PROMPT_PATH`. |
| `cron/task.json`, `config/cron_prompt.md` | **new.** The two jobs, and the job-runner prompt. |
| `miniagent/web/` | `login.html`, Google slot, `thinking` button, `who`/logout in the header, service-worker registration, PWA manifest + `sw.js` + icons + iOS meta, `manifest-src` CSP; later, no account copy on the Google page (`.note:empty`). |
| `.gitignore` | `client_secret*.json` and `client_secret.json`: the console file holds a secret and is read once at startup, never served. |
| `tools/tls-dev/` | **new, then retired.** CA minting, socat + CA-download rig, stop script. |
| `agentctl.py` | Default allow-host moved from the `sslip.io` test name to `franky.binzhu1070.com`; Google's redirect host is accepted automatically by the server. |
| `README.md` | Per-user persistence, PWA/HTTPS/SWAG sections, users and Google sign-in, proxy buffering, `--host 0.0.0.0`; date wording no longer claims "no scheduler". |
| `memory/web-access-2026-12-01.md` | **new.** Which public APIs answer from this box, with status codes and response sizes — the research behind the weather tool. |

---

## 4. Verification

Checks run just now, on the committed tree:

- `python3 -m compileall -q main.py agentctl.py miniagent` → clean;
- `node --check miniagent/web/app.js` → clean;
- `git ls-files config/` → only `cron_prompt.md` and `tools.json`, confirming
  the chat prompt is no longer in the repository (the local file is ignored).

Running server (pid 101297 after `agentctl restart`, `0.0.0.0:8765`, flags
from `server.json`:

```
--provider ollama --max-steps 12 --context-tokens 32768 --no-auth
--allow-host franky.binzhu1070.com
```

):

- `GET /status` → `401 {"error":"login_required","login":"/login"}` — the API is
  behind the login cookie now, even though the process was started with
  `--no-auth`;
- `GET /login` → 200, showing the app name, the subtitle and `Continue with
  Google`; zero matches for "No accounts yet", "Only accounts already listed"
  or "users.json";
- `GET /login/google` with `Host: 127.0.0.1` → `400 wrong_host_for_google`,
  naming `franky.binzhu1070.com`;
- `GET /login/google` with `Host: franky.binzhu1070.com` → `303` to
  `accounts.google.com`, `redirect_uri=https://franky.binzhu1070.com/login/google`,
  and `Set-Cookie: miniagent_oauth=…; Path=/login/google; Max-Age=600;
  HttpOnly; SameSite=Lax; Secure`.

Evidence from the live process's own files (not a browser test):

- `.miniagent/users.json` holds two rows, both provider `google`: `bin` with
  subject `107169972241489462584` (a callback completed and resolved to the
  existing row) and `sherry` by verified email, whose `subject` is filled on
  her first sign-in. The stale sub-id row is gone; the restarted server logged
  `users: 2 can sign in at /login`;
- `.miniagent/transcripts/` holds `default.json` (39 KB, operator), `bin.json`
  (19 KB), and the removed account's 3-message file — now orphaned and
  unreachable, but left on disk;
- `server.log` records the Google-mode starts; the latest says
  `users: 2 can sign in at /login` and `sign-in: Google
  (https://franky.binzhu1070.com/login/google)`, and an earlier start resumed
  `bin` with 15 messages;
- the scheduler delivered twice during testing: `cron: test-fire -> bin` and
  `cron: test-operator -> bin`. State file's `last_tick` is 23:20:13, matching
  the 5-minute interval in `task.json`.

**Not verified:** the Google round trip end-to-end from the public URL, PWA
installation on a phone, the rendered thinking toggle, and the weather tool
against the live model. No browser is available here; those checks need one.

---

## 5. Costs and limits, stated plainly

- **Google sign-in works on one host.** Google matches the redirect URI
  exactly, and a raw LAN IP cannot be registered at all (origins must be HTTPS
  except localhost). Every other name gets `wrong_host_for_google`; that is
  Google's rule, not this server's.
- **Transport security is the proxy's job.** The process knows the scheme only
  from the registered redirect URI. With the `http://localhost` URI it sets no
  `Secure` cookie, and on a LAN the sign-in cookie crosses the wire in clear.
- **Sessions are bearer tokens in a file.** They are 0600 and not in the
  transcript, but anyone who can read `sessions.json` can be that user. There
  is no per-device list or "sign out everywhere".
- **No account creation, no admin UI.** Adding someone means editing
  `users.json` and restarting, or calling `UserStore.upsert` from code. Deleting
  a row revokes the cookie on the next request.
- **Cron is at-most-once and single-process.** A stopped server sends nothing
  and replays nothing; a busy chat is skipped; a failed job is not retried; jobs
  run serially on the ticker thread, so a slow model delays the next tick (but
  the window rule means it still fires once). The rule language has no
  "every N minutes" or holiday calendar — only `HH:MM` and weekdays.
- **Every due job is a model call.** Two daily jobs are cheap; a task set that
  fires often is a task set that spends tokens quietly.
- **Thinking off is a request, not a guarantee.** The field is sent only when
  set and `"none"` is what Ollama's OpenAI-compatible endpoint honours; another
  backend may reject or ignore it. The setting is per conversation and not
  persisted.
- **Weather needs the network and a public place name.** The query leaves the
  box (to Open-Meteo/Zippopotam); the tool is built around a city or US ZIP, not
  a configured home location. The tool converts units itself, so `fahrenheit`
  must be asked for explicitly.
- **A fresh clone does not start.** The system prompt is required but no longer
  tracked, so `config/system_prompt.md` has to be created (or `--system-prompt`
  passed) before the first run. The README does not say so yet.
- **PWA caching is a versioned shell.** `miniagent-shell-v1` must be bumped when
  the shell changes, or an installed icon can keep serving old markup while
  `app.js` is fetched fresh.

---

## 6. TODO

- [ ] Browser test: sign in with Google from `https://franky.binzhu1070.com`,
      confirm the callback lands in `bin.json`, then install the PWA on the
      phone and confirm the icon opens the page without an address bar.
- [ ] Check the thinking toggle and a weather answer in the page, with the real
      model.
- [ ] **README is stale in several places:** the tree omits `cron.py`,
      `oauth.py`, `cron/` and `tools/`; there is no section for the scheduler or
      the weather tool; and it still lists `config/system_prompt.md` as part of
      the project after that file was untracked.
- [ ] **Make a clone boot:** ship `config/system_prompt.example.md` with a
      neutral prompt and a README line to copy it (or commit a neutral
      default). If the household prompt's presence in history matters, decide
      on a history rewrite separately.
- [ ] Retire the local CA fully: `tools/tls-dev/stop.sh`, remove *miniagent
      temporary CA* from any phone, then delete `tools/tls-dev/` and
      `.miniagent/tls/`.
- [ ] A real admin path for users (list/add/remove without editing JSON or
      restarting), and a per-device session list.
- [ ] Persist `reasoning_effort` only if the switch proves worth keeping across
      restarts; today it resets by design.
