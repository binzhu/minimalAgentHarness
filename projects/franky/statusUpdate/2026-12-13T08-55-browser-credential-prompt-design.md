> **Design only — tracked in `projects/franky/projectTracker.md`** (Open work). No code written; kept as the design reference.

# Browser credential prompt: the sub-agent asks the human, the credential never touches the model

Date: 2026-12-13
Status: design only — no code written. For review before implementation.

## The problem

The browser sub-agent (`browser_use`) runs real sites that need logins.
Today credentials would have to live in `browseruse/config.json` — stored on
disk, and one bad line away from the model's context if it ever ends up in a
tool result or an error message. The operator asked for a different flow:

> In the browser use session, instead of giving you username password, you
> prompt me for it. After I give it, without storing or passes to model, you
> just pass it to the browser tool call parameter.

So: the sub-agent hits a login wall, the **human** is asked, the answer goes
straight into the tool call, and the credential is never stored, never sent
to a model, never written to the transcript.

## Why this is not a new invention

Every piece of the required machinery already exists in the repo. This design
is mostly wiring existing parts together:

| Piece | Where it lives today |
|---|---|
| Sub-agent → main chat channel | `Toolbox.on_event` (miniagent/tools.py:90-92); the browser agent forwards progress through it (browseruse/custom/agent.py:196-210) |
| Turn pause / interrupt | stop button, `_busy` / `_compacting` gates, `Session.wait_idle` |
| In-memory secret, never persisted | bearer token: `secrets.token_urlsafe(32)` (miniagent/server.py:1104), compared with `secrets.compare_digest` (server.py:319) |
| Operator endpoints that bypass the transcript | `/restart`, `/stop`, `/shutdown` — all deliberately outside the conversation pipeline |
| Structured sub-agent result | the browser tool already returns a string summary; a structured variant is a small extension |

## The flow

1. **Detect.** The browser sub-agent reaches a login wall. Instead of a prose
   summary it returns a structured result, e.g.
   `{"status": "login_required", "site": "example.com", "fields": ["username", "password"]}`.
   Detection is heuristic (the engine's own page-state inspection, or a
   configurable list of sites that need login). This is the least certain
   part of the design — see "Open questions".

2. **Pause.** The session sees the structured result and moves the turn into
   a new state: **waiting for user input**. This is the main new machinery.
   Today a turn is either running or done; there is no paused-and-waiting
   state. The shape mirrors the existing busy/compacting gates.

3. **Prompt.** The pause is announced in the main chat through the existing
   `browser` event channel: a visible line like
   *"example.com needs a login — enter your credentials below"*. No new UI
   surface is required for the announcement itself.

4. **Collect.** The human types the credential into a **dedicated input**,
   not the normal message box. The normal box feeds the transcript like every
   other message; this one must not. The input posts to a dedicated endpoint
   (`POST /credentials`), the same operator-channel pattern as `/restart`.

5. **Hold.** The server keeps the credential **in memory only** — the bearer
   token pattern. No disk, no transcript, no `agent.messages`, no log line.
   It dies with the process. (Consequence, accepted: a server restart means
   re-entering it. Persisting it would violate the "without storing" rule.)

6. **Inject.** The paused browser tool call resumes with the credential
   supplied as a tool parameter, read from the in-memory slot at call time.
   The model never sees the prompt, the answer, or the injection point — it
   only ever sees that the tool call eventually returned.

7. **Resume / fail.** On success the turn continues normally. On failure or
   timeout the turn ends with a generic error; the credential is dropped.

## What the model sees, and what it does not

- Sees: that a browser tool call was made, and its eventual (credential-free)
  result or a generic failure.
- Does not see: the credential itself, in any form — not in context, not in
  a tool result, not in an error message, not in a log.

The prompt announcement (site name, field names) contains no secret and is
drawn as a live event, so it is harmless; but the design keeps the *answer*
off every model-facing channel.

## Sizing and risk

- ~150-250 LOC across miniagent/session.py (pause state), miniagent/tools.py
  (structured result + injection), miniagent/server.py (`POST /credentials`,
  in-memory slot), miniagent/web/ (dedicated input + endpoint wiring).
- Riskiest part: the pause/resume of an in-flight tool call. Mitigated by the
  existing stop/busy machinery, which already interrupts and coordinates
  turns; "waiting for credential" is the same shape as "compacting".
- Second risk: login-wall detection being heuristic. Mitigated by keeping it
  conservative — a false "login_required" just prompts the human, who can
  dismiss it; a miss just means the sub-agent reports failure normally.

## Open questions (for review before code)

1. **Detection:** how does the sub-agent know a login is required? Options:
   (a) the engine's page-state inspection returns a structured signal;
   (b) a configured list of sites that need login; (c) the sub-agent's model
   decides and emits a structured marker. (a) or (c) avoid pre-storing
   anything; (b) stores site hints but no secrets.
2. **Multiple credentials / re-prompts:** one credential per turn, or a small
   vault of named entries the human can pick from? The constraint says no
   storing, so the default is one-shot per prompt.
3. **Timeout:** how long does a paused turn wait before failing? Suggest a
   configurable timeout (minutes, not hours) so a paused turn cannot wedge
   the session forever.
4. **UI surface:** a dedicated input that appears only while paused (simplest,
   matches "only when asked"), versus a persistent credentials panel (more
   surface, more places a secret could leak). Default: the former.

## What this design deliberately does NOT do

- No persistence of credentials anywhere (memory only; dies with the process).
- No credential in the transcript, the model context, the archive, or logs.
- No automatic credential filling from config files.
- No sharing of credentials across chats or sessions.
