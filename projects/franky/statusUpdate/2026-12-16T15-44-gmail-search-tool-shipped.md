# Gmail search tool — shipped

**Date:** 2026-12-16 15:44 PST

## What changed

The chat agent can now search the user's own connected mailbox with Gmail
search syntax (`from:`, `subject:`, `after:`, `has:attachment`, `newer_than:`,
etc.). Results return date, sender, subject, message id, and a cleaned body
excerpt. Spam and trash are not searched unless the query says `in:anywhere`.

- **Tool:** `gmail_search(query, max_results?)`. Default asks for 5 results;
  capped by `gmail.search.max_results` (default 10, 1–50). Body excerpts are
  cleaned (HTML tags, quotes, signatures removed) and capped by
  `gmail.search.body_chars` (default 400, 50–4000).
- **Per-user:** each chat binds the tool to its owner's token. A user with no
  connected mailbox gets a clear "Gmail is not connected" error; the tool is
  still registered so connecting Gmail later works without a new chat.
- **Profiles:** `gmail_search` is an optional tool in `config/tools.json`;
  profiles with `"tools": "*"` or an explicit `gmail_search` entry get it.
  `email_triager` does not.
- **No new OAuth scope:** uses the existing `gmail.readonly` grant.

## Files

New:
- `miniagent/gmail/search.py` — Gmail query in, compact readable results out;
  skips deleted messages (`MessageNotFound`), caps body excerpts.
- `miniagent/gmail/tools.py` — binds `gmail_search` to one user's Gmail
  account (`client_factory` injectable for tests).

Changed:
- `miniagent/config.py` — `GmailSearchSettings`, `gmail.search` validation.
- `miniagent/server/server.py` — Gmail client/accounts are built before
  `make_chat` so each chat can bind `gmail_search`.
- `miniagent/agent/tools.py` — `gmail_search` in `OPTIONAL_TOOLS`.
- `config/tools.json` — schema and description with syntax examples.
- `config/sample.server.json`, `config/server.json`, `config/README.md`,
  `README.md`, `miniagent/gmail/__init__.py` — config block and docs.
- `tests/miniagent/gmail/test_gmail.py` — search formatting, cap, skip,
  empty query, tool binding, not-connected error, config validation.

## Verification

- `py_compile` over changed modules: pass.
- `tests.miniagent.gmail.test_gmail`: 40 tests, pass.
- Live config load: `gmail.search = (max_results=10, body_chars=400)`.
- `python3 agentctl.py restart` then status: running (pid 123605), both
  mailboxes polled.
- Live `search_mail` for `binzhu` on `in:inbox` with 2 results: returned real
  messages with cleaned excerpts and the limit note.

## Notes / open

- Only one page is fetched per call (no `nextPageToken` paging); narrow the
  query when the limit is reached.
- Attachments are not searched or listed; `has:attachment` matches the
  message only.
- Mail in Spam/Trash requires `in:anywhere`.
