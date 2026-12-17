# Franky project state

Where the project stands: current state and the shipped record. For what is
pending, see `projectTracker.md`. Status docs under `statusUpdate/` are the
historical record — one per change, implementation detail.

Last updated: 2026-12-16


## Current state

- **Server:** running from `python3 agentctl.py restart`; plain HTTP on
  localhost:8765, TLS at nginx, public host https://franky.binzhu1070.com.
- **Repo layout (post-refactor, commit `02fe577`):**
  - `miniagent/agent/` — the loop: harness, compaction, providers, tools,
    archive, per-agent config (`agents.py`, `context.py`).
  - `miniagent/server/` — HTTP: server, session, users, conversation, cron,
    events, lease, oauth. `python -m miniagent.server` works.
  - `miniagent/knowledge/` — user-global durable knowledge: append-only
    entries, derived index, capped hot tier, tools, per-chat checkpoints,
    scheduled whole-chat extraction, optional embeddings (derived vector
    cache, hybrid ranking), backfill CLI.
  - `tools/` — `browser/` (custom CDP engine + optional browser-use
    adapter) and `websearch/` (searxng, serpapi, serper, context.dev).
  - `agents/<name>/` — per-agent prompt folders: `system_prompt.md`,
    `agent.json` (prompt, max_steps, tools), `worklog/` for sub-agent runs.
  - `scratch/` — local test rigs, gitignored, not tracked.
- **Users:** `binzhu` is admin (`admin: true` in `.miniagent/users.json`,
  machine-local). `maxContext: 128000` set for `binzhu` (compaction at ~102k).
- **Chats:** each user keeps a list of chats (`.miniagent/chats.json`); the
  header's three-line button opens a drawer with new chat, rename
  (double-click, saved per keystroke) and delete (the files stay on disk).
  The open chat is `?chat=<id>`, and a pre-list transcript is adopted as the
  user's first chat. One agent is built per chat on first use. A chat starts
  with a random phrase and, after its first answer, a separate small model
  call names it (`agent/titling.py`); a name the person typed is never
  replaced.
- **Docs:** `/doc/<path>` viewer + editor for `projects/` and `documents/`;
  `/view/<doc_id>` for uploads. Bare `/projects/...` and `/documents/...`
  paths in chat auto-link. In chat, a document (chip, Open, or a bare path)
  opens in an overlay over the transcript, with Edit/Save inside; the
  `/view` and `/doc` pages remain for direct links. Both draw through
  `web/docview.js`.
- **Attachments:** 40 MB per image/document (text 1 MB), no page-count limit,
  uploaded byte for byte; iPhone HEIC converts server-side (`pillow_heif`).
  Public host needs an nginx body-size bump; localhost is unaffected.
- **Suggestion cards:** the model ends a reply with a `<<<suggestions>>>` tag;
  the harness strips it and emits the actions as cards above the composer.
  Replaces the old `suggest_actions` tool.
- **Transcript reload:** serves the live window + newest 1 sealed segment;
  older via scroll-back (3 segments per request). Reload draws each turn as
  one box, like the live turn.

## Shipped

| Date | Milestone | Status doc |
|---|---|---|
| 2026-11-27 | Session server, LAN exposure | `statusUpdate/2026-11-27T22-38-50-session-server-and-exposure.md` |
| 2026-11-28 | Web UI on LAN, no auth | `statusUpdate/2026-11-28T15-31-50-web-ui-lan-no-auth-plan.md` |
| 2026-11-29 | Memory staging, single user | `statusUpdate/2026-11-29T00-13-24-memory-staging-single-user-design.md` |
| 2026-11-30 | Date in prompt, restart | `statusUpdate/2026-11-30T10-03-date-in-prompt-and-restart.md` |
| 2026-12-01 | Persistent chat, auto compaction | `statusUpdate/2026-12-01T10-12-persistent-chat-and-auto-compaction.md` |
| 2026-12-01 | Phone app, Google sign-in, scheduled jobs | `statusUpdate/2026-12-01T23-25-phone-app-google-signin-and-scheduled-jobs.md` |
| 2026-12-02 | Machine-local config and samples | `statusUpdate/2026-12-02T21-48-machine-local-config-and-samples.md` |
| 2026-12-03/04 | Search tools (searxng, context.dev), browsing tools | `statusUpdate/2026-12-04T22-37-search-and-browsing-tools.md` |
| 2026-12-05 | Markdown answers, stop button | `statusUpdate/2026-12-05T23-35-markdown-answers-and-stop.md` |
| 2026-12-08 | Max context per user | `statusUpdate/2026-12-08T22-51-max-context.md` |
| 2026-12-11 | Compaction archive + scroll-back | `statusUpdate/2026-12-11T05-34-compaction-archive-and-scrollback-design.md` |
| 2026-12-11 | Transcript/context split | `statusUpdate/2026-12-11T20-05-transcript-context-split-design.md` |
| 2026-12-11/12 | Compaction fixes: never trims transcript, notice + log module, tokenizer counting | `statusUpdate/2026-12-12T07-23-…`, `statusUpdate/2026-12-12T08-47-…` |
| 2026-12-12 | Streaming scroll anchor | `statusUpdate/2026-12-12T11-32-streaming-scroll-anchor-plan.md` |
| 2026-12-12 | Vanished-message / dropped-system-prompt fix | `statusUpdate/2026-12-12T13-57-…` |
| 2026-12-12 | coding_agent sub-agent (design + shipped) | `statusUpdate/2026-12-12T15-30-coding-subagent-design.md` |
| 2026-12-12 | Reload matches live view; append-only during turns | (git policy status doc) |
| 2026-12-13 | Doom-loop detection + hardening | (commits bcfbd78, 3973364) |
| 2026-12-13 | Per-agent prompt folders + worklogs | (commit) |
| 2026-12-13 | File viewer (`/view/<id>`), markdown format, CSP fix | `cbbef69`, `7c3105e` |
| 2026-12-13 | Doc access: admin role, `/doc` viewer + editor | `d2fdf9d` |
| 2026-12-13 | Markdown auto-linking (URLs + repo paths) | `ca79006`, `9643be0` |
| 2026-12-13 | Doc viewer `?raw=1` fix; chat jump-to-bottom on send | `c0ff54d`, `608c1a8` |
| 2026-12-13 | Transcript reload: live + 1 segment, paged scroll-back | `cd04b45`, `6af125c` |
| 2026-12-13 | Reload draws a turn as one box like the live turn | `4e20990` |
| 2026-12-13 | Structural refactor: `miniagent/{agent,server}`, `tools/`, agent.json | `02fe577` |
| 2026-12-13 | Composer: photo menu, clipboard image, share-target | (commit) |
| 2026-12-13 | Slash autocomplete, action cards, lightbox, back arrow | `d3d8ecc` |
| 2026-12-14 | Doc viewer opens over the chat (overlay, shared `docview.js`, `/doc?meta=1`) | `statusUpdate/2026-12-14T16-18-doc-viewer-overlay-in-chat.md` |
| 2026-12-14 | 40 MB upload caps, no page limit, HEIC, tag-based suggestion cards | `statusUpdate/2026-12-14T09-30-uploads-40mb-heic-and-tag-suggestions.md` |
| 2026-12-14 | Multi-chat per user: `chats.py` index, `?chat=` on every route, drawer (`chatlist.js`) | `statusUpdate/2026-12-14T16-45-multi-chat-per-user.md` |
| 2026-12-15 | Memory knowledge distillation: user-global store, hot tier, write/search tools, backfill CLI | `statusUpdate/2026-12-15T19-18-memory-knowledge-distillation-design.md`, `statusUpdate/2026-12-15T19-21-knowledge-distillation-shipped.md` |
| 2026-12-15 | Knowledge scheduling: per-chat checkpoints, 5-minute idle extraction, startup catch-up, daily 03:00 safety net; compaction distiller removed | `statusUpdate/2026-12-15T20-45-knowledge-scheduling-shipped.md` |
| 2026-12-15 | Knowledge embeddings: optional unraid Ollama embeddings, derived vector cache, hybrid keyword+meaning ranking with keyword fallback | `statusUpdate/2026-12-15T21-20-knowledge-embeddings-shipped.md` |
| 2026-12-15 | Knowledge embedding model switched nomic-embed-text → embeddinggemma; SEMANTIC_MIN 0.55 → 0.40; vectors rebuilt | `statusUpdate/2026-12-15T21-39-knowledge-embeddinggemma.md` |
| 2026-12-16 | Gmail search tool: per-user `gmail_search` (Gmail query syntax), cleaned/capped body excerpts, config `gmail.search` limits | `statusUpdate/2026-12-16T15-44-gmail-search-tool-shipped.md` |
| 2026-12-16 | Gmail attachment tool: `gmail_attachment` lists/downloads attachments, per-user `/gmail/attachment/<key>` download link, `gmail.attachment.max_mb` cap | `statusUpdate/2026-12-16T16-20-gmail-attachment-tool-shipped.md` |
| 2026-12-16 | Document reader tool: `read_document` returns page text of PDF/Office/text files, page range, `tools.read_document` caps | `statusUpdate/2026-12-16T16-35-read-document-tool-shipped.md` |
| 2026-12-16 | Built web pages route: per-user `users/<user>/pages/` served at `/pages/<path>`, `pages.enabled` switch | `statusUpdate/2026-12-16T17-57-built-pages-route.md` |

