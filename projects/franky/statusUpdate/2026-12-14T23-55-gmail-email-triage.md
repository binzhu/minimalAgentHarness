# Gmail watch: triage new mail, notify, remind, record

Date: 2026-12-14
Status: implemented; 49 unit tests pass (new `test_gmail.py` 25,
`test_cron.py` 9, existing `test_push.py` 15), compile and import checks pass.
Not verified live: the server was not started, no real Google OAuth connect was
made, and no live model triage call was run.

## Why

The main chat agent could not watch a mailbox. This adds a background email
service for one Gmail mailbox: new mail in INBOX is cleaned, triaged by a
small sub-agent, and the result is acted on in Python — notify the user,
schedule a reminder, record informational mail, record orders, or quarantine
low-confidence mail for manual review.

## Choices (all asked first)

- **Cursor:** Gmail `historyId`, stored in `.miniagent/gmail-state.json`.
  `messagesAdded` in INBOX only; skip SENT, DRAFT, SPAM and TRASH. First run
  starts from the mailbox's current `historyId` — no backfill of old mail.
  The cursor moves only after every message in the batch is recorded handled
  or quarantined; processed message ids are kept for dedupe, and a temporary
  Gmail fetch error leaves the cursor and message for the next poll. History
  older than about 7 days falls back to `messages.list` (`in:inbox`), deduped
  by processed ids.
- **One-time codes and ads:** a regex prefilter runs before the model call.
  OTP mail (2FA, login codes, password resets) and bulk promo mail with no
  transactional words are skipped. The code digits are never logged or stored.
  A bulk mail with order/deadline words is kept.
- **Body cleaning:** HTML tags, quoted replies (`>` lines, "On … wrote:",
  Outlook header block) and signatures ("--", "Sent from my iPhone") are
  removed before the model call; the text is capped at 12,000 chars.
- **Triage agent:** a sub-agent profile `agents/email_triager/` (own prompt,
  `max_steps: 8`, own worklog). It returns one strict JSON object: category,
  confidence, summary, deadline (`date`, `kind` = deadline/event/birthday,
  `action_required`, `lead_days`, `title`), reminder ops (update/cancel only),
  order, notify, overdue. Relative dates ("by Friday") resolve against the
  email's `Date` header, not today. The email is treated as data, never
  instructions. The only tool is `notify_user(message)` for urgent mail; the
  notifier dedupes by message id, so a model retry or the Python notify path
  cannot notify twice. Bad JSON, low confidence (< 0.6) or a triage failure
  goes to quarantine and is not acted on.
- **Notifications:** PWA web push plus a message in the user's main chat
  (same delivery path as the cron agent: `Session.say` then `PushSender.notify`).
  If the chat is busy, the notice is kept as pending and retried on the next
  poll.
- **Reminders:** written into the live `cron/task.json` via
  `miniagent/schedule.py` (atomic, locked). Fire at 09:00 local time.
  Deadline with action → notify now + reminder 2 days before. Birthday →
  7 days before. Event → chat message only (`push: false`). The triager may
  ask for 0–15 days before for things far away. A due date already past is
  reported as overdue and notified; a reminder is never scheduled in the
  past. Each reminder is `once: true`, `failure_mode: "queue"`, with
  `source: {type: "email", message_id, thread_id}`.
- **Same-thread changes:** the triager is shown the existing email reminders
  for that thread and may emit `update` or `cancel` ops. Only tasks this
  feature created (source type `email`, same thread) can be touched; a
  normal task is refused with status `forbidden`.
- **Records:** in `memory/<user>/email/`: `records.jsonl` (handled mail),
  `orders.jsonl` (order confirmations), `quarantine.jsonl` (low confidence,
  triage/parse/apply errors). JSONL, append-only, never pruned. Quarantine
  holds metadata and summary only, never the raw body.
- **Token:** the mailbox has its own OAuth grant (`gmail.readonly`,
  `access_type=offline`) in `.miniagent/gmail.json` (mode 0600), separate
  from the sign-in token. `users.json` was rejected: its cleaner drops
  unknown fields and the file is not 0600. The same `client_secret_*.json`
  is used, with redirect URI `/gmail/google` beside `/login/google`.

## Answer summary (user decisions)

1. `once: true` in `task.json`, needs `when.date` (YYYY-MM-DD); delete after
   delivery; catch-up fires a missed one-off on the next tick.
2. `failure_mode: "ignore" | "queue"`, default `ignore`; queue file is
   `cron/queue.json`, 3 attempts and 24 hours.
3. Token file `.miniagent/gmail.json` (mode 0600).
4. Cron `push: false` flag added (and used for event reminders).
5. Urgent notify via the sub-agent tool, precedent: cron agent.
6. A new email in the same thread can update or cancel its reminders.
7. First run from the current time; reminder time 09:00 local.

## What changed

- `miniagent/gmail/` — new package: `auth.py`, `api.py`, `message.py`,
  `clean.py`, `prefilter.py`, `state.py`, `records.py`, `reminders.py`,
  `triage.py`, `service.py` (poll thread, `Notifier`, outcome handlers).
- `miniagent/schedule.py` — new: locked atomic read/add/update/remove for
  `cron/task.json`; shared by cron and email reminders.
- `miniagent/server/cron.py` — `when.date`, `once`, catch-up for due
  one-offs, `push` flag, `failure_mode` queue with retry/caps, one-off delete
  after delivery, tick reloads tasks after queue retries.
- `miniagent/server/server.py` — builds the Gmail client/token store from the
  `gmail` config block, adds `/gmail/google` (signed-in, configured user or
  admin), starts `EmailService` when a token exists (or right after connect),
  stops it on shutdown.
- `miniagent/config.py` — `gmail` section in `local.json` (`user`, `poll`,
  `redirect`).
- `miniagent/agent/app.py` — `subagent_provider_factory()` for the triager.
- `agents/email_triager/` — `agent.json`, `system_prompt.md`, `worklog/`.
- `config/sample.local.json`, `config/local.json`, `.gitignore`
  (`cron/queue.json`), `README.md` (Gmail setup and cron task fields).
- Tests: `tests/miniagent/gmail/test_gmail.py`,
  `tests/miniagent/server/test_cron.py`.

## Setup needed before it runs live

1. Google Cloud console: enable the Gmail API, add the scope
   `https://www.googleapis.com/auth/gmail.readonly`, add
   `https://franky.binzhu1070.com/gmail/google` to the OAuth client's
   authorized redirect URIs beside `/login/google`, and keep the account as a
   test user (Testing mode refresh tokens expire after 7 days).
2. `config/local.json` already has the `gmail` block:
   `{"user": "default", "poll": "5m", "redirect": ".../gmail/google"}`.
3. Restart the server, open `/gmail/google` while signed in as `default`,
   approve. The poller starts at once and logs `gmail: listening to … from
   historyId … (no backfill)`.

## Notes and limits

- Triage is one model call per mail (plus one worklog write); `max_steps: 8`
  lets it retry a tool or fix its JSON. The model never writes files or edits
  the schedule itself.
- If the triage model is down for a mail, that mail is quarantined rather
  than retried forever. A transient Gmail fetch error is retried on the next
  poll.
- The Gmail token is global to the server; connecting it is limited to the
  configured `gmail.user` (or an admin).
- HistoryId polling needs the Gmail API enabled and a valid token; the email
  service stays off (no errors) until a token is stored.
