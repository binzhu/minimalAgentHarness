# Status Update — web UI over LAN, no auth (built)

**Date:** 2026-11-28 15:31 PST (plan) → 22:20 PST (built)
**Repo:** `~/diyAgentHarness` (branch `main`, 6 commits)
**Status:** implemented and committed (since 2026-11-28; the tree has moved on far past this). This file began as a plan;
the plan below has been rewritten to say what shipped and where it differs.
Previous note: `statusUpdate/2026-11-27T22-38-50-session-server-and-exposure.md`.

---

## 1. Goal

Serve a browser chat UI from the existing server process, on the same box,
reachable by other machines on the LAN, with **no authentication**.

One server-side conversation, many browser windows, all kept in sync:
a tab that opens loads the current transcript and then follows the event
stream; a tab that sends shows up in every other tab; a second sender while a
turn runs is refused, never preempted.

Consequence up front: this box becomes a LAN-wide remote shell. See §5.1.

---

## 2. What was built

| File | Lines | Change |
|---|---|---|
| `miniagent/web/index.html` | 635 (new) | the whole front end: inline CSS + JS, no build step, no dependencies |
| `miniagent/server.py` | 531 (+129/−9) | `--no-auth`, `--allow-host`, Host allowlist, `GET /`, `GET /transcript`, token-only `/shutdown` |
| `miniagent/session.py` | 358 (+28) | `_turn_msg_start`, `transcript()` |
| `agentctl.py` | 633 (+8) | flag plumbing only |

`harness.py`, `providers.py`, `tools.py`, `main.py`: **0 lines changed.**

### Endpoints now

| Route | No-auth mode | Notes |
|---|---|---|
| `GET /` , `GET /index.html` | open | read from disk per request, `no-store`, `nosniff`, CSP `default-src 'none'` |
| `GET /transcript` | open | `{messages, since, busy, seq}` — the resume point, not a turn |
| `GET /events?since=N` | open | unchanged SSE fan-out |
| `POST /turn`, `POST /reset` | open, no lease | `409 busy` if a turn is running |
| `GET /status` | open | unchanged; also feeds `/status` and `/context` in the page |
| `POST /shutdown` | **token only** | a page cannot hold the token, on purpose |
| `POST /attach`, `/ping`, `/detach`, `/takeover` | unused by the page | left intact for `agentctl` |

### Flags

- `--no-auth` — refuses a wildcard bind (exit 2), warns on startup, and drops
  the lease requirement on `/turn` + `/reset`.
- `--allow-host <name[:port]>` — repeatable; extra entries for the `Host`
  allowlist beyond the bind address, `localhost`, and the machine's hostname.
- `agentctl.py start|serve` accepts both and passes them through.

Launch for a LAN session on this box (`wlp1s0`, port free):

```
python3 -m miniagent.server --host 10.20.30.170 --no-auth
# ready: http://10.20.30.170:8765/  no auth  pid N
```

---

## 3. How the windows stay in sync

The lease is **not** used here. `Session._busy` is the only lock, and it was
already atomic inside `start_turn` and already mapped to `409` by `_result`.

```
window A ──POST /turn──┐                 ┌── SSE ──> every window, A included
window B ──POST /turn──┘  first wins ────┘        409 busy for the loser
```

- **Open / reload a tab** → `GET /transcript`, paint history, open
  `/events?since=<since>`. No attach, no ping, no takeover, no TTL.
- **Send** → the page does not draw its own message: `start` carries `task`,
  so the text appears once, from the stream, in every window.
- **Second sender** → `409 busy`, rendered as a hint. Nothing is killed.
- **Finished turn** → every window already has the content from `delta`s;
  the sender's composer re-enables on `turn_end`.
- **Dedupe** → `record.seq <= lastSeq` is ignored, except for `gap`.
- **Recovery** → `resync()` (transcript, then reopen the stream) on load, on
  `gap`, on a rolled-back turn (`turn_end {ok:false}`), and on stream error,
  because a restarted server reuses sequence numbers.

`transcript()` exists because the replay ring holds only 2000 events: it
returns the messages plus the sequence to resume from, and **excludes the
in-flight turn** while one is running, so that turn arrives once, from events.

---

## 4. Where this differs from the plan

| Plan said | Shipped | Why |
|---|---|---|
| browser joins the lease: `sessionStorage`, `/attach`, `/ping` every 15s, Take over button | no lease at all | A lease exists to arbitrate *writers*, and `/turn` already refuses when busy. The lease only added a 60s lockout after a reload and a rival relationship with `agentctl attach`. |
| "any change to `session.py`: zero lines" | +28 lines | the 2000-event ring cannot rebuild a long conversation |
| bind `192.168.x.x:8765`, allowlist by hand | `--allow-host` + auto entries | the actual address is `10.20.30.170`; the allowlist is built after bind so `--port 0` still works |
| static HTML/JS/CSS | one inline file | no build step, and nothing else to serve or cache |

Kept from the plan as written: Host allowlist as the DNS-rebinding guard
(403 `forbidden_host`, checked before anything else in both `do_GET` and
`do_POST`), specific-IP bind, token on `/shutdown`, `textContent` everywhere.

### The page

- Renders `textContent` only. Model and tool output is same-origin text that
  could `POST /turn` with `run_python`, so HTML rendering would turn a chat
  message into code execution. CSP `default-src 'none'` backs this up.
- Reasoning goes in a `<details>`; tool results in `<details><pre>`; streamed
  vs buffered dedupe keys on `delta.kind === "content"` (not on "any delta",
  which is the latent reasoning-only-answer bug in `main.py`'s `render()`).
- Slash commands, mirroring `agentctl`'s prompt: `/help`, `/?`, `/status`,
  `/context` answered locally from `GET /status`; `/reset` posts and lets the
  `reset` event clear every window; `/shutdown`, `/detach`, `/exit`, `/quit`
  explain why they do not apply to a tab. Unknown slash text goes to the
  model, as in the CLI. `/status` has no "owner" line — the page holds no
  lease, so it reports idle/working from `busy` instead.
- Three bouncing dots while the model has produced nothing yet, removed on the
  first character (content *or* reasoning), kept through a step that ends in
  tool calls, cleared on `turn_end`. `prefers-reduced-motion` turns the
  animation off.

---

## 5. Catches

### 5.1 No auth means every device on the LAN has your shell — the headline

`run_python` is arbitrary code execution as the user running the server.
`read_file`/`write_file` constrain the *path*, not what the code does once it
runs. Anyone who can reach port 8765 gets that. The workspace is the repo
root, so `.miniagent/server.json` is inside it too.

`--no-auth` prints this on startup. If the LAN is not single-trust, bind a
WireGuard/Tailscale address instead — zero code, and makes "no auth"
defensible.

### 5.2 DNS rebinding

A page on `evil.com` whose name re-resolves to the LAN IP is same-origin, so
it can read responses and drive turns. This is why the `Host` allowlist is not
optional, and why it rejects unknown names before routing.

### 5.3 The browser's 6-connection ceiling

Browsers cap ~6 connections per origin **across tabs**, and each open tab's
`EventSource` holds one forever. So ~5 synced windows; at 6 the pool is full
and `POST /turn` cannot get a socket. Fix, if it ever matters, is
`BroadcastChannel` leader election in the page — the server cannot help, it is
`HTTP/1.0`.

### 5.4 A rolled-back turn is deleted for everyone

`del messages[turn_start:]` on a failed turn means a turn everyone watched
vanishes from history. The page treats that as "re-read the transcript"
rather than patching the screen. Same for `gap`.

### 5.5 No hot reload, and a restart costs the conversation

`GET /` reads the file per request, so page edits need only F5. Python edits
need a restart, and the transcript is in memory only — no persistence layer,
by design. Graceful stop waits for an in-flight turn (120s), `--now` does not.

### 5.6 Smaller ones

- One SSE record per token (`delta`); the page appends one text node per
  record. Fine at LAN latency, would thrash on a slow model with a big page.
- Plaintext on the wire: no credential to steal, but the conversation and tool
  output are readable on the LAN.
- A restarted server reuses sequence numbers, hence `resync()` on `onerror`
  instead of trusting the replay.

---

## 6. Verification

Run and passing, with a stub provider and a throwaway script (there are no
tests in the repo):

- `python3 -m compileall -q miniagent agentctl.py main.py` → ok
- `node --check` on the page script → ok
- HTTP: `GET /` 200 + CSP; `GET /transcript` empty / mid-turn / post-turn
  (mid-turn excludes the in-flight turn); `POST /turn` without a lease → 202;
  second `/turn` → `409 busy`; SSE replay `start, delta, delta, assistant,
  final, turn_end`; roles `[user, assistant]`; `since == seq` when idle;
  `Host: evil.example` → 403; `localhost:<port>` → 200; `/shutdown` with no
  token → 401; unknown route → 404; token mode still 401 on `/turn` and `/`.
- `_host_entry("::1", 8765)` returned `"::1"` (the `:\d+$` regex ate `:1`) —
  fixed with a colon-count gate; unit-checked.
- Page script in node against a DOM shim: command dispatch (`/reset` posts
  once, `/shutdown` never posts, a typo'd slash command reaches the model),
  and the dots lifecycle across all five cases.
- Both `--help`s list the new flags.

**Not verified:** anything visual. There is no browser on this box, so
rendering, the dot animation, scroll behaviour, and real two-window sync are
unexercised. Everything above is logic-level.

---

## 7. TODO

- [x] `--no-auth` / `--allow-host` / Host allowlist in `server.py`
- [x] `GET /` static serving (one inline file, no build step)
- [x] `GET /transcript` + `Session.transcript()`
- [x] Event rendering incl. separate `reasoning` channel and `gap` handling
- [x] Token still required on `/shutdown`
- [x] Slash commands in the page
- [x] Typing indicator
- [ ] Open it in a real browser; two windows, one turn, then a race
- [ ] Document `--no-auth` and the LAN caveat in `README.md` (flags are only
      in `--help` today)
- [ ] `BroadcastChannel` leader, only if >5 tabs is a real usage pattern
