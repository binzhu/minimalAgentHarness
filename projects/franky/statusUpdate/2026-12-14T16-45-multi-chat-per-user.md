# Several chats per user, with a drawer to switch them

Date: 2026-12-14
Status: implemented; `py_compile`, `node --check` and `scratch/chats_check.py`
(67 checks) pass, and the live server restarted cleanly and answers `/status`,
`/transcript` and `/chats` with and without a chat id. Not clicked through in a
browser yet: the drawer, the double-click rename and the 3-dot delete are
unverified on screen. The model-made title has not been seen in a live turn
(no model call was made here).

## Fix after the first restart: every request without `chat` crashed

`_wanted_chat` read `parse_qs(...).get("chat")[0]`, but `parse_qs` returns no
key at all for a blank value — so a request with no `chat` (`/status` on the
first page load, a bare `/transcript`) raised `IndexError` and the handler
closed the connection. The page could not load. The fix reads the list
safely; the rig now covers no `chat`, `?chat=` and a bare `?chat`.

## Why

An account owned exactly one conversation: the account id *was* the chat id,
so one transcript, one uploads folder and one archive. This ships the tracker's
item 7 (multi-chat): each user keeps a list of chats and the page shows a
drawer to switch, name and delete them.

## Choices (asked first)

- **An existing transcript becomes the first chat.** A user who already had a
  conversation keeps it, listed first, with its history intact. Nothing had to
  be moved on disk: that chat's id is the account id, so its file, uploads and
  archive paths are unchanged.
- **The open chat is in the URL (`?chat=<id>`).** Not localStorage. Both cost
  the same per request, but the URL also gives reload, bookmark, back/forward,
  a clickable link, and two tabs on two chats. Writing the chat into the URL
  is about 20 lines; per-tab state in storage is not possible at all.
- **Delete hides the chat and keeps its files.** The transcript, uploads and
  memory archive stay on disk; only the list entry is marked deleted, so a
  delete is never a loss and a deleted chat cannot be adopted again.
- **The placeholder name is not replaced by the first message.** A new chat is
  named by a random phrase (`fantastic bike`) until the person renames it.

## What changed

### 1. `server/chats.py` — the list

`ChatIndex` keeps one JSON file (`<runtime>/chats.json`) with, per user, the
chats: `{id, title, created, updated, deleted}`. Reading a user's list is also
what gives them their first chat: the index adopts an old transcript (probed
through `_legacy_transcript`) or starts a brand-new chat, so the page always
has one and deleting the last chat leaves a fresh one behind.

- Ids are `alice` (a chat from before this change) or `alice/3f9a1c2b` (new),
  so the owner is readable from the id, the paths stay inside one namespace,
  and `Conversation._slug`/`UploadStore` need no change.
- Titles come from two short word lists; a rename trims and caps at 120 chars,
  and an empty title is kept as empty (the drawer shows `untitled chat`).
- Stored entries are cleaned on load: an id that fails `CHAT_ID` or names
  another user is dropped, not trusted.

### 2. `server/server.py` — the chat id on every request

- `Handler.chat` resolves the chat from `?chat=` **within the caller's own
  list** (`ChatIndex.list`), and falls back to the most recently used chat.
  A chat id belonging to another user therefore never resolves; it falls back
  to the caller's own chat.
- New routes: `GET /chats` (list), `POST /chats` (create), `POST /chats/title`
  (`{chat, title}`, one small write per keystroke), `POST /chats/delete`
  (`{chat}`; refused with 409 while that chat's turn runs).
- `ChatRegistry.drop` releases a deleted chat's agent and closes its event
  subscribers.
- `make_chat` reads the owner from the chat id (`owner_of`) for the context
  budget and the reasoning level, and passes `on_turn` so a used chat moves to
  the top of the list.
- Startup runs `ChatIndex.ensure("default", "default")`: the operator's agent
  is built before any page asks, so its id must already be listed or the first
  request would make a second, empty chat beside the running session.

### 3. `web/chatlist.js` — the drawer

A separate module (`window.ChatList.mount(...)`), like `docview.js`: it owns
the list and nothing else, and asks the page to switch chat through
`onSelect`. It never touches the transcript.

- The header's three-line button opens a drawer over the chat (backdrop click
  or Escape closes it).
- `new chat` creates one and opens it.
- Each row: the name, and a `•••` at the right whose popup holds a `✕`.
  The popup opens on hover (CSS), on focus (keyboard) and on click (a phone
  has no hover).
- One click on a name opens that chat — delayed by 220 ms so a double-click
  does not switch chats first — and two clicks turn the name into a field.
  Every keystroke saves the title; clicking away (blur) ends the edit. Saves
  for one chat go through a single writer with one pending value, so a burst
  of keys cannot arrive out of order and leave an old title.

### 4. `web/app.js` — the chat the page shows

- `currentChat` comes from `?chat=`; `chatUrl(path)` appends it to every
  chat-scoped request: `/transcript`, `/events`, `/history`, `/status`,
  `/turn`, `/stop`, `/reset`, `/reasoning`, `/upload`, `/image/<id>`,
  `/file/<id>`. `/me`, `/capabilities`, `/restart` and `/logout` stay as they
  were.
- `startChats` runs before the first transcript read: the URL wins when it
  names one of the user's chats, else the list's newest chat is opened and the
  URL is rewritten (`replaceState`) to name it.
- `openChat` throws the page's per-chat state away — stream, turn,
  suggestions, scroll-back pages, note queue — and asks for the new
  transcript. `pushState` makes Back return to the previous chat.
- Drafts are per chat (`miniagent.draft:<chat>`), so a half-written message
  never jumps from one chat into another.
- The share-target redirect keeps `chat` and drops only `shared`.

`Cron` used to take a task's user id as the chat id, which would have sent a
scheduled reply into an unlisted chat id once a user's chats were no longer
named after them. It now maps the user to their most recently used chat
(`chat_id_of`, wired in `main`), so a job lands in the chat the page opens.

### 5. The first answer names the chat (option 1: a separate call)

A chat starts as `fantastic bike`. After its first finished answer, a small
separate model call names it (`venice trip budget`). The alternative — a title
tag inside the first answer — was rejected: it would have to be stripped from
the stored message, the wire messages, the archive, the compacted summary and
the streamed text, and it would ask the answer to do two jobs.

- `agent/titling.py`: the instruction, the briefing (first question + first
  answer, cut to 800 chars each) and `clean_title`, which drops quotes, a
  `Title:` label, markdown and a trailing full stop, keeps the first line and
  cuts to 60 chars at a word boundary. `suggest_title` never raises.
- `Session` gained `on_first_turn(question, answer)`: called once, from its own
  thread, after the first turn that ended on a real answer (`final_answer`),
  and only while the record holds exactly one user message. The turn thread is
  never held by it, and `_compacting` is not touched.
- `ChatIndex` gained `source` (`placeholder` / `auto` / `user`) and
  `auto_title`. A generated name replaces only a placeholder: a name the person
typed wins, even if the model answers a moment later. A file written before
`source` existed is read by shape: a two-word name from the word lists (or an
  empty one) is a placeholder, anything else is the person's.
- The drawer re-reads `/chats` each time it opens, so a new name shows up
  without a reload. While the drawer is already open, a name that changes
  behind it appears on the next open.

### 6. Scheduled jobs follow the same rule

### 7. Assets and docs

`chatlist.js` is in `WEB_ASSETS` and the service-worker shell (cache v26);
`index.html` holds the button, the drawer markup and the CSS (`z-index` 74/75,
above the image lightbox at 60 and the document overlay at 70). README tree
updated.

## Notes and limits

- One agent per chat is built on first use and kept in memory, as one per user
  was before. A user with many chats costs more memory; the registry drops a
  chat when it is deleted.
- `chats.json` and the transcript file are separate writes. A crash between
  them can leave a chat listed with no file (it opens empty) or a file with no
  entry (unlisted, bytes intact).
- A rename bumps `updated`, so a renamed chat jumps to the top of the list.
- Double-tap on a phone does not rename a chat; only a mouse double-click does.
