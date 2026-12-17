# read_document tool — shipped

**Date:** 2026-12-16 16:35 PST

## What changed

The chat agent can now read the text of a document file in the workspace,
such as an email attachment saved by `gmail_attachment`.

- **Tool:** `read_document(path, start_page?, end_page?)`. Reads PDF, Word,
  Excel, PowerPoint, markdown and plain text. Returns the cleaned text page
  by page. Scanned pages with no usable text layer say so and need OCR or
  vision; image files are refused.
- **Page range:** `start_page` and `end_page` read only part of a long
  document. Output is capped by characters and by pages per call.
- **Config levers:** `tools.read_document.max_chars` (default 3500,
  500–4000) and `tools.read_document.max_pages` (default 20, 1–100).
- **Layout:** the reading logic lives in `miniagent/attachments/read.py` and
  reuses the existing format table and poppler/LibreOffice pipeline in
  `paged.py`. The tool wrapper resolves paths inside the workspace, like
  `read_file`, so a path cannot escape.
- **Profiles:** `read_document` is a regular workspace tool in
  `config/tools.json`; `franky` (`tools: "*"`) gets it. Sub-agent profiles
  that list tools explicitly do not get it.

## Files

New:
- `miniagent/attachments/read.py` — document text reader.
- `tests/miniagent/attachments/test_read.py` — PDF/text reading, page range,
  cap, scan note, path escapes, config validation (7 tests).

Changed:
- `miniagent/agent/tools.py` — `read_document` implementation and
  `_page_arg` helper.
- `miniagent/config.py` — `ReadDocumentSettings`, `tools.read_document`
  validation.
- `config/tools.json` — `read_document` schema; `gmail_attachment`
  description now points to `read_document`.
- `config/sample.server.json`, `config/server.json`, `config/README.md`,
  `README.md` — config block and docs.

## Verification

- `py_compile` passed.
- `tests.miniagent.attachments.test_read` and
  `tests.miniagent.gmail.test_gmail`: 56 tests, pass.
- Live check: downloaded a real PDF email attachment (177 KB, one page) from
  the connected `binzhu` mailbox and read it as text with `read_document`.
- `python3 agentctl.py restart` then status: running (pid 124984); live config
  loads `tools.read_document = (max_chars=3500, max_pages=20)`.

## Notes / open

- The text result is still capped by the shared toolbox output cap
  (4000 characters), so `max_chars` is allowed up to 4000.
- Scanned PDFs and image attachments are not OCR'd; the tool says OCR or
  vision is needed.
- Office reading depends on LibreOffice (`soffice`) being installed, as the
  existing attachment reader already does.
- A chat-turn end-to-end call through the model was not run.
