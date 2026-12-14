# Status Update — today's date in the prompt, and a `restart` that keeps its flags

**Date:** 2026-11-30 10:03 PST
**Repo:** `~/diyAgentHarness` (branch `main`, 7 commits)
**Status:** implemented and covered by a stub test. **Not verified against the
live model**, and the running server still executes the old process.
Previous note: `statusUpdate/2026-11-29T00-13-24-memory-staging-single-user-design.md`.

---

## 1. The trigger

Asking the running agent "what's the date?" produced a `run_python` call. The
cause is not a hidden router — the harness has none, the model picks — but the
prompt: `config/system_prompt.md` said "run_python to check a computation", and
"what day is it" reads as one. Nothing in the prompt said the harness already
knew the date, and nothing in the environment told the model either.

Requested:

1. a date question is answered from the prompt, not a tool call, unless the
   user explicitly asks for a live check;
2. no per-turn rewrite of the system message, because that invalidates the
   model server's cached prefix (KV);
3. the lowest-effort way to keep the date right while a session spans days.

---

## 2. Decisions

### 2.1 Derive it; do not schedule it

A cron job that stamps the conversation at midnight was considered and
rejected:

- the session lives only in the server process (`session.py` keeps no
  persistence), so a cron job would have to mutate another process's
  `messages` — racing a turn that may be mid-flight;
- a laptop suspended at 23:50 misses the job; a derived value cannot be missed;
- the cost is one `date.today()` — microseconds — so the scheduler buys nothing.

The date is a function of the clock, not state. Compute when read.

### 2.2 Read the clock, not `date(1)`

`date` is a subprocess over the same C `localtime()` the module calls, a few
milliseconds later, with PATH and sandbox failure modes attached. If the two
ever disagreed, the tools' own timestamps would be wrong too, so there is no
"more accurate" shell source to shell out to. If the literal `date` output is
ever wanted, only `today_line()`'s body changes.

### 2.3 Recompute every turn, rewrite only on change

This is the shape the request proposed, and it is what the code does:

```
line = date_line()                      # every turn: one clock read
if line == last_line: return            # same day: touch nothing
system_prompt = base + "\n\n" + line    # new day: one rewrite
messages[0]["content"] = system_prompt  # in place; history untouched
```

Consequence: an ordinary turn leaves the system message **byte-identical** —
same string object, so the model server's prefix cache survives. A day rollover
costs exactly one rewrite (one re-prefill) per conversation, which is the
minimum for a date that must be correct.

---

## 3. What changed

| File | Change |
|---|---|
| `miniagent/clock.py` | **new.** `today_line()` → `Current date: 2026-11-30 (Monday, local time).` ISO date (sorts, parses), weekday (dates are discussed as "next Friday"), "local time" (the clock the tools share). |
| `miniagent/harness.py` | `Agent.date_line` field (callable, default `today_line`); `__post_init__` keeps the un-stamped `_base_prompt`; `_refresh_system_prompt()` called from `run()` and `context_report()`. |
| `config/system_prompt.md` | One paragraph: the last line is today's date; answer from it; run a tool for the date only when explicitly asked for the live clock. |
| `README.md` | Tree lists `clock.py`; config section explains the injected line, why per-turn, why no scheduler, and the `date_line=` override. |

The prompt as the model now receives it ends with:

```
Rules:
1. One tool call at a time unless the calls are independent.
...
3. When you are done, reply with a short plain-text summary and no tool calls.

Current date: 2026-11-30 (Monday, local time).
```

Placed after the rules on purpose: the last lines of a long prompt are the ones
attended to when the answer is short.

### 3.1 Details worth keeping

- **`_base_prompt` is captured once.** Appending to `system_prompt` in place
  would stack a new date line every day; the base copy makes the stamp
  idempotent.
- **`messages[0]` is edited in place**, not re-seeded, so a day rollover does
  not touch history or the rollback invariant in `session._turn`.
- **`/reset` re-seeds for free.** `Session.reset()` clears `messages`, so the
  next `run()` takes the `if not self.messages` branch and rebuilds the system
  message — stamped with the current day.
- **The marker stays unique.** The first wording of the policy paragraph quoted
  `` `Current date:` ``, so the string appeared twice in the prompt. It now says
  "the last line of this prompt", leaving one occurrence — the field itself.
- **`/context` stays honest.** `context_report()` refreshes first, so the
  "system prompt" row is the message that will actually be sent.
- **The web transcript is unaffected.** `session.transcript()` already filters
  out system messages.

---

## 4. Also committed here (done earlier in this session; "uncommitted" here meant at write time — all committed now)

- **`agentctl restart`** — stops and starts without attaching, relaunching with
  the running server's recorded `flags` from `server.json` rather than `start`'s
  loopback defaults; explicit flags on the command line win. Restart's parser
  uses `argparse.SUPPRESS` so "not mentioned" is distinguishable from "set to
  the default" (this fixed `restart --port 8765` being silently ignored).
  Servers started before `flags` was recorded are read back as
  `--host/--port`, with `--no-auth` detected by a tokenless `GET /status`.
- **`run_terminal_command`** — shell tool (schema + implementation +
  `system_prompt.md` bullet + README example). Documented as an isolation of
  convenience: the shell's cwd is the workspace, not a sandbox.
- **LAN serving** — `--host 10.20.30.170 --no-auth` for the browser UI, with the
  wildcard-bind refusal and the `Host` allowlist.

## 5. Verification

Stub provider + stub toolbox (no model contact):

- first turn seeds `POLICY TEXT` + the date line; the date matches `date +%F`
  and `date +%A`;
- a second turn on the same day leaves `messages[0]["content"]` **the same
  string object**, and the provider receives that same object both times;
- simulating a rollover to 2026-12-01 produces exactly one rewrite, one
  `Current date:` occurrence, and keeps all 7 messages;
- `Session.reset()` + one turn re-seeds the stamp;
- `context_report()` system-prompt chars equal the stamped message length;
- `python3 -m compileall -q main.py miniagent` clean.

Earlier in the session, by hand: `restart` kept `10.20.30.170:8765 --no-auth`
(page 200), `restart --port 8766` moved the port, `restart --port 8765` moved it
back, and `restart` with nothing running started a server.

**Not verified:** whether gemma actually abstains from `run_python` on a date
question. The prompt tells it to; that is the only lever short of testing it.

## 6. Costs and limits, stated plainly

- One prompt-prefix invalidation per conversation per day. Unavoidable if the
  date must be current; irrelevant to local Ollama, visible on a paid API.
- The line is **date only**. "What time is it?" and "how long until midnight?"
  still need a tool, which is why the prompt carves out "live clock".
- The stamp lives in memory, like everything else in the session. A restart
  loses the transcript (and re-stamps on the next turn).

## 7. TODO

- [ ] `python3 agentctl.py restart` so the live server runs this code (drops the
      current transcript).
- [ ] Ask the live model for the date and confirm no tool call.
- [ ] **Still open:** the web UI does not load from the user's device over the
      LAN, though the server answers 200 on `10.20.30.170:8765` locally and the
      firewall has the port open. Next step is to read `.miniagent/server.log`
      for a request from that device; no request so far means wrong address,
      guest/AP isolation, or a device-side proxy.
- [ ] The memory design note above is still design only.
