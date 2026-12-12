# Status Update — persistent session server + exposure plan

**Date:** 2026-11-27 22:38 PST
**Repo:** `~/diyAgentHarness` (branch `main`, 5 commits)
**Working tree (at the time):** `M .gitignore`, `?? agentctl.py`, `?? miniagent/server.py`, `?? miniagent/session.py` — nothing committed then; all of it is committed now and the server has moved far past this note

---

## 1. What was built

Goal: turn `miniagent` from a one-shot CLI into a long-running server with **one persistent in-memory session**, attachable/detachable terminal clients.

Three new files, existing code untouched (`harness.py`, `providers.py`, `tools.py`, `main.py` = 0 lines changed):

| File | Lines | Role |
|---|---|---|
| `miniagent/session.py` | 330 | `Session`, `Subscriber`. Lease, single-turn execution, rollback, event ring, status report. |
| `miniagent/server.py` | 420 | HTTP/1.0 + SSE transport. Routes, token auth, SSE loop, pidfile/flock, `server.json`, signals. |
| `agentctl.py` | 625 | Client: `start / serve / attach / stop / status`, slash commands, SSE reader thread, ping thread. |

Plus `.gitignore` now ignores `.miniagent/`.

### Architecture

```
agentctl (terminal)  ──HTTP──>  server process  ──>  Session ──>  Agent
   owns rendering                owns transcript        owns lease + event ring
```

- Transcript lives **only in the server process**; dies with it (no persistence, by design).
- Detach closes the terminal client, never the session.
- SSE (`GET /events?since=N`) is one-way; commands go on separate short connections, so a dropped command connection cannot corrupt a turn.

### Endpoints

| Route | Auth | Notes |
|---|---|---|
| `POST /attach` | token | 200 granted, 409 if held |
| `POST /takeover` | token | **409 `turn in progress, please wait`** if busy |
| `POST /detach`, `/ping`, `/turn`, `/reset` | token + lease | 401 `lease_lost` if not owner |
| `GET /status` | token only | deliberately lease-free |
| `GET /events?since=N` | token only | replay from ring buffer |
| `POST /shutdown` | token only | `?now=1` skips graceful wait |

---

## 2. Decisions (all settled)

**Session & lease**
- One session, ever. `/reset` clears context; no per-user sessions.
- Lease nonce = `secrets.token_hex(16)` (32 hex chars), **TTL 60s**, refreshed by any authenticated call. Client pings every 15s; SSE sends `:hb` every 15s.
- **Takeover only when idle.** An active turn is never aborted — refuse with 409 and a "please wait" message.
- Stale lease: cheapest clean handling now (TTL expiry), no auto-reconnect (manual only).
- `--takeover` never prompts; refusal exits **1** on both the flag and no-flag paths. Confirmation prompt only for interactive `attach` on a TTY.

**Rollback invariant**
- `turn_start = len(messages)` at turn start.
- On any non-`final_answer` end — `max_steps`, `provider_error`, exception — `del messages[turn_start:]`.
- Context never grows from a failed turn.

**Transport**
- HTTP + SSE, bearer token, **no TLS** (explicit: not exposed to the internet yet), binds loopback by default.
- Token covers the whole surface including `run_python` — token = code execution as the user, treated as a real secret.
- `server.json` written mode `0600`; token never logged; pidfile enforced with `flock` for one instance.

**Shutdown**
- Graceful by default: waits up to 120s for an idle moment, `?now=1` immediate, second SIGINT forces.
- `attach`/`takeover` return 503 `shutting_down` once shutdown begins.

**Client**
- `quit`/`exit` (no slash) detach, mirroring `main.py`.
- Piped (non-TTY) attach refuses with exit 1 + a hint instead of hanging.

---

## 3. Verification performed

- **26-check scripted suite** (`FakeProvider`, deleted after): lease grant/refuse/expiry, 401 on wrong token, busy takeover 409, idle takeover 200 + old lease invalidated, replay-since replays a whole turn, `/reset`, provider-failure rollback to 0 messages, `/shutdown` then socket dead. **0 failures.**
- **Real CLI lifecycle** against a dead endpoint (`MINIAGENT_BASE_URL=http://127.0.0.1:9/v1`): start / already-running / status / attach / stop; `kill -9` then `start` recovers a stale `server.json`; `serve`; slash commands; non-TTY refusal; `--takeover` against a live foreign lease.
- `python3 -m compileall -q miniagent agentctl.py main.py` → ok.
- **Not verified:** real interactive terminal rendering (only piped stdin exercised).

---

## 4. TODO

Code comments already carry observer/lease notes near `LEASE_TTL` in `miniagent/session.py`.

- [ ] **Observer clients** (read-only attach, multiple concurrent). Currently one lease, one stream owner.
- [ ] **Lease-per-stream** — today every SSE subscriber sees the whole session regardless of ownership.
- [ ] **Visual check of streaming output** in a real TTY (`python3 agentctl.py serve`).
- [ ] Cosmetic: non-TTY input leaves the `you      ` prompt and output on one line.
- [ ] Decide on commit (nothing staged; three new files + `.gitignore`).
- [ ] No tests exist in the repo; the verification scripts were temporary.

---

## 5. Front end: Telegram vs browser UI (backend-only cost)

Assumption: single-user, single-session, no uploads.

| Option | Backend lines | Where |
|---|---|---|
| Telegram bot | **~250** | new module; `session.py` 0, `server.py` 0 |
| Browser UI | **~120** | additive in `server.py`; `session.py` 0 |

Telegram is *more* backend work despite being the smaller product, because the browser reuses the existing SSE/turn/lease machinery while the bot needs a new transport (long-poll, `editMessageText` as the streaming primitive, 4096-char splitting, escaping, its own process lifecycle).

Multi-user on either side ≈ **+250–400** and a real `Session` refactor. A Telegram webhook variant trades the ~60-line poll loop for cert/ingress work without being cheaper.

---

## 6. Port-forward + auth (open question, decided in discussion)

**Conclusion: page delivery is not a security boundary; the API is the only gate.** Auth already exists (bearer token on every route). No second "front-end password."

Current `server.py:144` reads only `Authorization: Bearer …`. That works for `fetch` but **`EventSource` cannot send headers** → `/events` is unreachable from a browser as written. This is the one real code gap.

Planned change (~20 lines in `server.py`):
- `POST /login {token}` → `Set-Cookie: ma_token=…; HttpOnly; SameSite=Strict; Path=/` (add `Secure` once TLS exists).
- `_authorized()` also accepts the cookie via `http.cookies.SimpleCookie` + `secrets.compare_digest`.
- Prefer this over `?token=` on the SSE URL: query tokens land in access logs, proxy logs, and devtools.
- CSRF: `SameSite=Strict` + no CORS headers is sufficient; an `Origin` check on POST is optional defense-in-depth.
- `agentctl` keeps using the header path, unchanged.

Infra gap (the important one): **no TLS + port-forward means the token crosses the internet in cleartext**, and so does every command the agent runs. Anyone on any hop can capture it and bypass the UI with `curl`. Options:
1. **Cloudflare Tunnel / Tailscale Funnel** — TLS + no open port, optional Access auth before Python. Zero code. Recommended.
2. **Tailscale / WireGuard** — device identity as auth; best effort/security ratio for personal use.
3. **Caddy/nginx on 443** with Let's Encrypt, optional basic auth on `/`.

Never without TLS. If a port is forwarded, bind `--host 0.0.0.0` (not `127.0.0.1`) and expect scans.

---

## 7. How to run it

```bash
python3 agentctl.py start            # daemon, 127.0.0.1:8765, logs to .miniagent/server.log
python3 agentctl.py status
python3 agentctl.py attach           # or `serve` = start + attach
python3 agentctl.py stop [--now]
```

Verify `.miniagent/server.json` (host, port, token, pid, mode 600) when `status` complains; the pidfile is expected to linger because the lock dies with the process.
