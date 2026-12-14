# Uploads to 40 MB with HEIC support; suggestion cards move to a response tag

Date: 2026-12-14
Status: implemented, tested in the live chat, committed as `1352488` (unpushed).

## What changed

### 1. Upload caps: 40 MB, no page limit

- `MAX_DOC_BYTES` and `MAX_IMAGE_BYTES` both raised to **40 MB**
  (`miniagent/attachments/limits.py`); text stays at 1 MB.
- `UPLOAD_LIMIT` in the server raised 12 → **56 MB** — uploads are base64 data
  URLs, so a 40 MB file costs ~53 MB of JSON body.
- **Page cap removed entirely** (`MAX_PAGES = 20` deleted from `paged.py`).
  Bytes are the only gate now; the zero-pages check stays.
- Per-turn counts unchanged: 4 images + 3 documents.

### 2. Images upload byte for byte — and iPhone photos work

The client-side canvas shrink (downscale to 1568px, re-encode JPEG) is gone:
`app.js` now reads images via `FileReader` and sends the original bytes, like
documents. The consequence was iPhone **HEIC** photos, which the server could
not read. Fix: server-side conversion.

- New `miniagent/attachments/heic.py`: magic-byte detection (ftyp + HEIF
  brands — `isom`/`avif`/plain `mif1` deliberately not matched), decode via
  `pillow_heif`, re-encode JPEG at the **original resolution**, quality 92,
  alpha composited on white. `pillow_heif` is imported lazily so it stays a
  dependency of this one path, not of every boot.
- `store.py` converts at upload time and checks the **cap before decoding**,
  so an oversized photo is refused without paying full-decode cost.
- Dependency: `pip` bootstrapped via `ensurepip --user`, then
  `pillow_heif 1.9.0` in user site-packages. System Python untouched.

### 3. Suggestion cards: from tool call to a response tag

The old mechanism — a `suggest_actions` tool call per turn — cost an extra
step and a follow-up model message. It is replaced by a **transient tag in the
model's reply** (`suggest_actions` removed from `tools.py` + `config/tools.json`):

```
<<<suggestions>>>
[{"label": "...", "message": "..."}]
<<<end suggestions>>>
```

- New `miniagent/agent/suggestions.py`: `extract_suggestions(text)` →
  `(clean_text, actions)`. **Always strips**: complete blocks, malformed JSON,
  and unterminated blocks are all removed; only parseable blocks produce cards
  (max 3). The awkward marker is deliberate — ordinary prose and JSON examples
  can't collide with it.
- The harness strips **right after the provider returns, before storage**, so
  the tag never enters the transcript, the reload path, the next turn's
  context, or the model's own view of the conversation. Actions ride the
  existing `suggest` event — no new channel.
- Frontend: deltas stream raw, so a display filter hides complete blocks,
  blocks still streaming in, and partial markers at the tail (from 4 chars, so
  an ordinary `<` in prose is safe). SW cache v23.
- **Lifecycle** (per the operator's spec): cards are buffered mid-turn, drawn
  at `turn_end`, and dismissed only when the **next turn starts** (plus
  error/reset). Typing or attaching does *not* dismiss them.
- Reload survival (`session.py`, parallel session): the last turn's actions
  are kept in memory (`_last_suggest`), never written to disk, served in
  `/transcript` as `suggestions`, and cleared on new turn / reset — so a
  refresh between turns doesn't drop the buttons.

### 4. The users.json wipe: sign-in was erasing operator-set fields

The doc viewer started answering **403 `out_of_scope`** for `bin` on
`/doc/projects/...`: the scope check only lets admins and the operator read
`projects/`, and `bin`'s record had silently lost `"admin": true` — and
`"maxContext": 128000` — from `.miniagent/users.json` at 07:53 that morning.

Root cause, found in `users.py` + the OAuth callback:

- The Google sign-in callback builds the identity from the provider profile —
  which carries only name/email/`sub` — and calls `users.upsert(who)`.
- `upsert` did `self._users[index] = cleaned`: a **whole-record replacement**.
- `_clean` keeps `admin`/`maxContext` only if present on the input. The
  provider profile has neither, so **every Google sign-in erased both
  fields**. The code comment claimed upsert "records the sub beside" the row;
  it actually replaced the row.

Fixes, in order of scope:

- **Data:** `bin`'s record restored by hand (`admin: true`,
  `maxContext: 128000`). `users.json` is gitignored machine-local state, so
  this lives on disk only.
- **Code (`users.py`):** `upsert` now **carries `admin`/`maxContext` over**
  from the existing record when the incoming one does not carry them —
  an explicit incoming value still wins, fresh rows gain no phantom fields.
  Rig-tested: sign-in-shaped upsert keeps both fields and still updates
  `subject`, fields persist to disk, repeated sign-ins (3x) are stable.
- **Deferred:** the stricter invariant discussed afterwards — "auth can add
  identity (fill empty `subject`/`email` on hand-added rows), never change
  it" — was not adopted; the carry-over version shipped instead. Revisit if
  profile renames ever need to propagate.

### 5. Suggestion-trigger rule made mechanical

The first live gap: a turn ending in a plain "go ahead?" confirmation got no
cards, because the rule said "when the user plausibly needs to choose how to
proceed" — a judgment call that read as multi-option only. The rule in both
franky prompt files is now structural: **if the reply ends by asking the user
to decide, approve, or confirm anything — including yes/no — the reply MUST
end with a suggestion block**; the only block-free case is a purely
informational answer. "Do not use it every turn" is replaced by that
informational exclusion. (Prompts load at boot, so this needs the restart.)

## Verified

- Parser suite: 7 cases (well-formed, malformed JSON, unterminated,
  no-marker passthrough, 5→3 cap, None/plain, multi-block) — all pass.
- Upsert merge: 5 cases (fields survive a provider-shaped upsert, persist to
  disk, explicit value wins, fresh rows unaffected, 3x repeat stable) — all
  pass.
- HEIC: detection positives/negatives, clean refusal on undecodable input,
  JPEG/PNG byte-for-byte passthrough, cap-before-convert ordering, 41 MB
  refusal.
- `py_compile`, `tools.json` valid, app.js brace check, rigs (file_viewer 37,
  view_smoke, server_repro) — all green.
- **Live in the chat**: tag-based cards rendered correctly (confirmed by the
  operator), including after a real image upload (jellyfish photo 🪼 — first
  byte-for-byte upload in anger).

## Lessons from this session

- **A "restarted" server isn't restarted until the PID changes.** Three
  restart attempts were reported; the process (PID 6075, Dec 13 22:47) never
  changed and silently served stale code — including a stale 8 MB cap that
  looked like a second limit hiding in the code. `ps -o pid,lstart` on
  `miniagent.server` is the one-truth check; the eventual real restart loaded
  everything.
- The old client shrink was hiding two problems at once: it made oversized
  phone photos "work" by re-encoding them, and it converted HEIC to JPEG
  invisibly. Removing it surfaced the real format story.
- **Sign-in flows must not rewrite records they know nothing about.** A
  provider profile is identity, not configuration; anything the operator set
  by hand must be merged, never replaced. The comment claiming the merge
  existed is what made the bug survivable in review.
- **Grep for the exact string before trusting a diagnosis.** The doc-viewer
  error is `out_of_scope`; an early grep for `not_of_scope` (misread from the
  screenshot) ruled the repo out and sent the investigation toward a
  phantom git host. The user's exact URL settled it in one step.

## Pending

- **Restart**: loads everything above — the users.json restore (the running
  process still holds the old record in memory, so `/doc` keeps 403-ing
  until then), the upsert fix, and the new prompt rule.
- **Push**: `d3d8ecc` + `1352488`, one `git push`, on explicit word.
- nginx body-size cap for the public host (`client_max_body_size 60m;`) —
  needs operator action; localhost is unaffected.
- Known tradeoff, accepted: a 100-page scan under 40 MB now attaches in full
  and costs ~1k tokens/page in image mode. Compaction absorbs it.