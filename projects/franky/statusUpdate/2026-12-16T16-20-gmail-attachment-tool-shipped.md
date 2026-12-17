# Gmail attachment tool — shipped

**Date:** 2026-12-16 16:20 PST

## What changed

The chat agent can list and download attachments from one email in the
user's own connected mailbox.

- **Tool:** `gmail_attachment(message_id, attachment_id?)`. With only
  `message_id`, it lists the message's attachments (name, type, size,
  attachment id). With `attachment_id`, it downloads that file, saves it
  under `users/<user>/gmail/attachments/`, and returns a markdown download
  link `[name](/gmail/attachment/<key>)`.
- **Search:** `gmail_search` now adds an attachment summary line to each
  result that has attachments.
- **Download route:** `GET /gmail/attachment/<key>` serves the saved file
  with `Content-Disposition: attachment`. It is signed-in only and reads
  only the signed-in user's own folder.
- **Limits:** `gmail.attachment.max_mb` (default 10, 1–100) caps each
  download. Files over the cap are refused before the bytes are fetched
  when Gmail reports the size.
- **Profiles:** `gmail_attachment` is an optional tool in `config/tools.json`;
  profiles with `"tools": "*"` or an explicit entry get it. Binding filters
  by the profile's tool list.
- **No new OAuth scope:** uses the existing `gmail.readonly` grant.

## Files

New:
- `miniagent/gmail/attachments.py` — attachment parts of a message, base64url
  decode, stable-key save/read, safe filename and header helpers.
- `miniagent/gmail/tools.py` was rewritten as `bind_gmail_tools` binding
  `gmail_search` and `gmail_attachment`.
- `projects/franky/statusUpdate/2026-12-16T16-20-gmail-attachment-tool-shipped.md`.

Changed:
- `miniagent/gmail/api.py` — `get_attachment` REST call and client method.
- `miniagent/gmail/search.py` — attachment summary line in results.
- `miniagent/config.py` — `GmailAttachmentSettings`, `gmail.attachment`
  validation.
- `miniagent/server/server.py` — `/gmail/attachment/<key>` route and handler;
  chat binding passes the user's attachments folder and profile tool list.
- `miniagent/agent/tools.py` — `gmail_attachment` in `OPTIONAL_TOOLS`.
- `config/tools.json` — `gmail_attachment` schema.
- `config/sample.server.json`, `config/server.json`, `config/README.md`,
  `README.md`, `miniagent/gmail/__init__.py` — config block and docs.
- `tests/miniagent/gmail/test_gmail.py` — attachment parsing, decode, safe
  save/read, header sanitising, tool list/download/limit/error tests,
  search attachment line, config validation.

## Verification

- `py_compile` over changed modules: pass.
- `tests.miniagent.gmail.test_gmail`: 49 tests, pass.
- Live config load: `gmail.attachment = GmailAttachmentSettings(max_mb=10)`.
- Live download for `binzhu`: found a `has:attachment` message, downloaded
  `mailer-45267.jpg` (169 KB), saved and read back identical bytes; search
  output included the attachment line and tool hint.
- `python3 agentctl.py restart` then status: running (pid 124361).
- HTTP check on the running server: signed-in bearer GET returned 200 with
  `application/pdf` and `Content-Disposition: attachment`; anonymous GET
  returned 401; an invalid key returned 404.

## Notes / open

- Only one page of Gmail results is fetched when searching.
- Downloaded files stay in `users/<user>/gmail/attachments/`; a repeat download
  of the same attachment overwrites the same key.
- The tool result also names the saved local path, so the agent can read the
  file with `read_file` or other tools when needed.
- The chat-level end-to-end tool call from a real chat turn was not run.
