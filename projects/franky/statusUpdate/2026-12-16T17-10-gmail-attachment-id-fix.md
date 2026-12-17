# Gmail attachment download — fix for rotating attachment ids

**Date:** 2026-12-16 17:10 PST

## Problem

`gmail_attachment` listed attachments, but the following download call failed
with "has no attachment with id ...". Gmail can issue a new attachment id on
every `messages.get` fetch. The tool used the id from the earlier listing and
re-fetched the message, so the ids did not match.

## What changed

- `miniagent/gmail/attachments.py`: new `resolve_attachment(fresh, cached,
  attachment_id)`. It matches by exact id, then falls back to the part's
  position in the earlier listing.
- `miniagent/gmail/tools.py`: `bind_gmail_tools` keeps the last listing per
  message id (32 messages max). On download it resolves the requested id
  against the fresh message parts and calls `attachments.get` with the fresh
  id.
- `tests/miniagent/gmail/test_gmail.py`: `RotatingIdClient` and
  `test_attachment_download_tolerates_new_gmail_ids` reproduce Gmail's id
  rotation.

## Verification

- `tests.miniagent.gmail.test_gmail`: 50 tests, pass.
- Live tool call for `binzhu`, message `1a1fb265ca25551c` ("work orders"):
  listed 3 attachments, then downloaded `BIN 1.pdf` (5,223 bytes,
  `%PDF-1.7`) using the id from the listing.
