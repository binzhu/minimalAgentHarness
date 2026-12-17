"""Gmail: watch one mailbox, triage new mail, and act on it.

The feature is split into small modules with one job each:

* `auth.py`     — the mailbox's own OAuth token, kept apart from sign-in
* `api.py`      — the Gmail REST calls (profile, history, messages)
* `message.py`  — a Gmail message JSON -> one `Email` record
* `clean.py`    — HTML, quoted replies and signatures out of the body text
* `prefilter.py`— one-time codes and ads, rejected before any model call
* `state.py`    — the historyId cursor, processed ids and pending notices
* `records.py`  — the email handling folder, orders file and quarantine log
* `reminders.py`— reminder dates, and edits to the cron schedule
* `triage.py`   — the email triager sub-agent and its strict JSON outcome
* `service.py`  — the poll loop that connects all of the above
* `search.py`   — on-demand Gmail search, formatted for a tool result
* `attachments.py` — attachment parts of a message, saved under a stable key
* `tools.py`    — binds `gmail_search` and `gmail_attachment` to one user

The main chat agent uses `gmail_search` for past mail and `gmail_attachment`
to list or download one message's attachments. The server starts
one `EmailService` beside `Cron`; it is off when no mailbox token is stored.
"""
