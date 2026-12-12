# Status Update — archive on compaction, numbered segments, scroll-back (design)

**Date:** 2026-12-11 05:34 PST
**Repo:** `binzhu/minimalAgentHarness` (branch `main`)
**Status:** implemented — the archive system ships in `miniagent/archive.py` (committed; see `98e5a90` and later compaction commits). This note is kept as the historical design record.
Supersedes: `statusUpdate/2026-11-29T00-13-24-memory-staging-single-user-design.md`.

**Superseded in part by:** `statusUpdate/2026-12-11T20-05-transcript-context-split-design.md`.
Two things here are reversed there: the *"reset archives first"* invariant
(§8.1, §11.5) — `/reset` now clears the working conversation only and leaves the
sealed segments untouched — and the UI behavior of resyncing on compaction. The
transcript is now an append-only *record* (sealed segments + an active window)
that compaction seals but never redraws, and the summary is context-only, never
a transcript message. The archive *write* path described below (`archive.py`)
is unchanged and still in use.

---

## 1. What changed from the 11-29 note

The earlier note proposed a separate scheduler: a daily 1am stage, a `.stage`
marker, retention after 45 days, and distillation triggered by deletion. This
note drops all of that.

The new rule is one sentence: **compaction is the archive trigger.** Every time
the transcript is compacted, the messages that are dropped are written to a
numbered file, and the summary is written to a summary file. Nothing else
runs on a clock.

Reasons:

- Compaction already fires on a turn boundary. `_tail_start()` cuts forward to
  a `user` message, so the dropped set never splits a turn from its answer.
  The old plan needed a seal job to get this property.
- Compaction already produces a summary, with one model call we already pay.
  The old plan added a second model call per day.
- A cron job that lives in the server dies with the server. A system timer
  fixes that, but a system timer needs a catch-up rule, a lock, and a marker to
  be safe. Removing the timer removes all three problems.
- Compaction already happens automatically at 80% of the window. The user
  never issues a command. That was a requirement; it is already true.
- The requirement "always keep the full transcript" is what forces the
  archive, because compaction currently replaces and discards the older
  messages. That is the whole point of this note.

Retention, distillation and `memory.md` are **out of scope** here. They come
after, on top of the same segments. Nothing in this note deletes data.

---

## 2. Requirement, as stated

- Keep the full transcript forever. Never delete it.
- Chunk it automatically. Do not ask the user to run a command.
- Chunk at natural boundaries, not on a clock.
- Each chunk should be about the same size.
- Chunks must be ordered so the user can scroll up to load older ones.
- Context is loaded live: the current window plus the latest summary only.
  A light chat that never compacts keeps its full context and is not limited.
- Per-user, about 2 users now. Path is `memory/<user>/…` from the start.
- The agent must not run Python on the host in the target design
  (sandboxing comes later), so archive reads must be server-side tools, not
  shell commands.

---

## 3. What the current code gives us

| Anchor | Fact | Why it matters here |
|---|---|---|
| `Compactor.compact()` | splits `system`, computes `cut`, then `older = body[:cut]`, `tail = body[cut:]`, and sets `messages[:] = system + [summary] + tail` | `older` **is** the segment. No new cut logic is needed. |
| `Compactor._tail_start()` | `cut = max(len(body) - keep_tail, 0)`, then walks forward to the next `user`; returns `None` unless `0 < cut < len(body)` | the dropped set always ends on a turn boundary. Tool calls stay with their results. |
| `COMPACT_AT = 0.8`, `KEEP_TAIL = 8`, `DEFAULT_CONTEXT_TOKENS = 262144` | trigger is `0.8 × window` tokens | segment size is set by the window, so files come out nearly the same size. |
| `Session._maybe_compact()` | runs at the **start** of `_turn`, under the turn lock; on exception it emits `error` and returns; emits `compact` on success | the archive write belongs here: nothing is mid-flight, no turn can start underneath it. |
| `Session._turn()` → `_persist()` → `FileTranscriptStore.save()` | writes the whole payload to a temp file, then `os.replace`; unlinks the file when messages are empty | atomic already. Compaction has replaced the raw messages before this save, so the raw text is gone unless we write it out first. |
| `Session.reset()` → `Conversation.reset()` | `messages.clear()` then `save()` → **unlinks the file** | a chat that never compacted is destroyed by reset. Archive first. |
| `Session.transcript()` | returns every message except `system`, plus `since` / `busy` / `seq` | returns the whole list. Scroll-back needs a paged read instead. |
| `Compactor._summarise()` | one `provider.complete()` call, budget `max(4000, limit_tokens × 2)` characters | the summary is bounded, so a summary file is small and predictable. |
| summary message shape | `{"role": "user", "content": SUMMARY_HEADER + summary, "time": …}` | the latest summary is already the first message after `system`. "Latest summary only" needs no new load path. |
| `estimate_tokens()` | chars ÷ 4 | already the project's size rule. Do not introduce a tokenizer. |
| `config/tools.json` | agent has `read_file`, `write_file`, `run_python`, `run_terminal_command` | the agent can read the archive by shell today, and cannot after sandboxing. This is why the search tool must live on the server. |

---

## 4. Design

### 4.1 Layout

```
memory/<user>/
  archive/0001.jsonl      # the messages compaction 1 dropped
  archive/0002.jsonl
  summaries/0001.md       # the summary as of compaction 1
  summaries/0002.md
  index.jsonl             # one line per segment
  live.json               # latest summary + recent tail (today's transcript file)
```

`live.json` is unchanged. It already holds `[system, summary, tail…]`, so the
live context is "latest summary + current window" for free.

`archive/` plus `live.json` is the full transcript, with no message stored
twice: segments hold only dropped messages, `live.json` holds only the tail and
the latest summary.

### 4.2 Index line

One line per segment, appended at the same time as the segment:

```json
{"seq":2,"from":"2026-12-04T22:10:00Z","to":"2026-12-06T08:41:00Z","messages":142,"bytes":1183420,"summary":"summaries/0002.md"}
```

- `from` / `to` are ISO-8601 UTC, so a human and the agent can both read them.
- `seq` is zero-padded to 4 digits in the filename: `0002.jsonl`.
- The file name is a **handle**, not a key. The date lives in the index and in
  the segment header.

### 4.3 Segment header

First line of every segment, so a file describes itself even if the index is
lost or damaged:

```json
{"kind":"segment","seq":2,"from":"…","to":"…","messages":142}
```

Records follow, one message per line, exactly as they appear in the
transcript. JSONL means `grep` works on it directly.

### 4.4 Write points

| When | What |
|---|---|
| `Compactor.compact()`, after the model returns a summary and before `messages[:]` is replaced | write `archive/NNNN.jsonl` from `older`; write `summaries/NNNN.md`; append the index line |
| `Session.reset()`, before `messages.clear()` | archive the live messages as one final segment, then clear. **No model call**: the index line carries `"summary": null`. Reset ends a thread, so a summary nobody will load is a wasted call. |
| `Session.transcript()` | unchanged: the live window only |

Order matters: write the segment **after** the summary succeeds. If the model
call fails, `compact()` raises, `_maybe_compact()` emits `error` and returns,
and the transcript is untouched. No segment is written for a compaction that
did not happen, so the archive cannot get a hole.

### 4.5 Idempotency without a state file

The next sequence number is derived from the folder: `max(existing) + 1`.

Guard against a crash between the segment write and `_persist()`: if the newest
segment already ends at the time of the last dropped message, do not write it
again. One comparison against the last line of the newest file. No marker
file, no `.seal`, no catch-up logic.

### 4.6 Full segment

`0.8 × window` tokens is about 210k tokens for the default 262k window, so
segments are large but very even. A single turn with a huge tool result can
still exceed that. If a segment is more than ~1.5× the window, split it at a
record boundary into `0002.p1.jsonl` and `0002.p2.jsonl`, and list both in the
index line. This is a rare fallback, not part of the naming scheme.

### 4.7 Summary drift

`compact()` places the previous summary at `body[0]`, so it lands inside
`older` and is re-summarized on the next pass. Two consequences:

- The summary is a summary of a summary, and errors accumulate.
- The kept `summaries/NNNN.md` files are the safety net: the raw text is always
  in the segment, so a bad summary can be rebuilt later.

Optional improvement, ~2 lines: strip `SUMMARY_HEADER` from `body[0]` and pass
it to the model separately as "previous summary", rather than mixing it in
with the raw messages. That labels it correctly and stops the model from
mistaking it for something the user said.

---

## 5. Finding an old event

The number alone cannot answer "the incident on 12/5". The index can.

```
1. read index.jsonl                -> segment whose from/to contains 2026-12-05
2. read archive/0007.jsonl         -> search the text
3. widen to 0006/0008 if needed
4. answer with the date and the segment number
```

Cost: two reads. Four lookup paths exist with no new infrastructure:

| Question | Path |
|---|---|
| "12/5 last year" | `index.jsonl` → one segment |
| "the disk-full thing" | `grep` the `archive/` folder |
| "what was going on in December" | read the `summaries/*.md` for that range |
| "show me the message" | segment + `seq`, jump the UI |

`grep` is viable because segments are JSONL. A heavy year is roughly 100
segments × ~1 MB, so a full scan is about 0.2 s.

**Sandbox consequence:** after sandboxing the agent has no shell on the host,
so `grep` and `read_file` over `memory/` will not work for it. If the agent
must find old events itself, give it a server-side tool:

```
search_archive(query: str | None, from: str | None, to: str | None)
  -> [{seq, from, to, matches: [{time, role, snippet}]}]
```

One function. No embeddings, no vector store. At 2 users and ~100 segments,
grep and an index line are cheaper, faster and debuggable by eye. Distillation
can add a topic map later, over the same segments.

---

## 6. Scroll-back

Display only. Old messages never enter the prompt.

- **New endpoint:** `GET /history?before=<seq>&limit=<n>` returns whole
  segments, newest first. Contiguous numbers make the cursor just the number.
- **Label a page from the segment header** (`from` / `to`), not from
  `message["time"]`. Not every message is guaranteed to carry a time.
- **Client keeps loaded pages, keyed by `seq`.** A `turn_end` or `compact`
  event refreshes only the live window. Dropping loaded pages makes the scroll
  jump.
- **Sentinel at the top** of the list: when it enters the viewport, fetch the
  next segment. Hold the scroll position while inserting above.
- **Cap loaded pages** (for example 10) and drop the oldest nodes. The archive
  is on disk; the DOM is not.

Same `/history` endpoint also lets the user jump to a specific segment from a
search result.

---

## 7. What this design drops

| Dropped | Why it is safe |
|---|---|
| 3am daily seal job | compaction is the trigger, and it is already automatic |
| system cron / systemd timer | nothing runs on a clock any more |
| `.seal` marker, catch-up for missed days | no missed days exist; segments are numbered and derived from the folder |
| separate daily digest | the compaction summary is the digest |
| 45-day retention | contradicts "never delete"; revisit only on request |
| week-based file names (`w1`, `w9p1`) | a segment can cover 3 weeks or 2 days, so a week label would be wrong. Weeks come from `from`/`to` when filtering. |
| index of summaries for RAG | grep over segments is enough at this scale |

Kept from the 11-29 note: `memory/<user>/` layout, `index.jsonl` as the only
index, one concern per module, no database.

---

## 8. Risks and open points

1. **`reset()` destroys a light chat.** Confirmed in code: `reset()` clears
   messages, then `FileTranscriptStore.save()` unlinks the file. A chat that
   never compacted has no segment, so it is lost. Fix: archive before reset.
   This is the one hole in "always keep the full transcript" and it must be
   closed in the same change.
2. **A chat that never compacts has no segments.** That is intended (the user
   does not want a light chat limited), but it means the only copy of a light
   chat is `live.json`, rewritten whole every turn. Acceptable at that size.
   It is also the reason item 1 matters.
3. **`limit_tokens = 0` turns compaction off entirely**, and therefore the
   archive too. `--context-tokens 0` would silently mean "no archive". Either
   document that, or make the archive independent of `needed()`.
4. **Compaction failure means no segment.** By design, but it also means a
   transcript can grow without archiving while the model keeps failing. The
   `error` event fires; watch it.
5. **`live.json` grows until the first compaction.** For a 262k window that is
   up to ~1 MB of text rewritten per turn. Fine. It is not a reason to seal.
6. **Segment size depends on the window**, so changing `--context-tokens`
   changes file size for future segments only. Files will be uneven across a
   config change. Not a problem; worth knowing.
7. **Two users on one machine:** one directory per user, and the archive
   belongs to the user, never to the chat id. `_slug()` already keeps names
   filesystem-safe.
8. **The agent editing its own archive.** Today it has `write_file` and
   `run_python`. Until sandboxing, the archive is read-only by policy, not by
   permission. Do not treat it as tamper-proof yet.
9. **Slash commands are for testing only.** `/reset`, `/compact`, `/context`
   and the rest stay on this machine, for this operator. The other user gets a
   chat box and scroll-back, nothing else. So no feature may depend on a
   command being typed: compaction is automatic, the archive is automatic,
   and scroll-back has no command at all.

---

## 9. Modules

| File | Change | Contents |
|---|---|---|
| `miniagent/archive.py` | new, ~150 lines | `Archive` with `write_segment(older, summary, seq)`, `next_seq()`, index append, `.p1`/`.p2` split |
| `miniagent/compaction.py` | ~20 changed | pass `older` and the summary out; call the archive; optional previous-summary separation (§4.7) |
| `miniagent/session.py` | ~15 changed | archive before `reset()`; keep `compact` event payload |
| `miniagent/server.py` | ~30 changed | `GET /history?before=&limit=` |
| `web/index.html` | ~60 changed | paged scroll-back, sentinel, keep-position, page cap |
| `config/*.json` | small | archive dir, size cap multiplier |
| `tools.py` / `config/tools.json` | optional, ~40 | `search_archive` |

`harness.py` and `providers.py`: **0 lines changed.**

Estimate for the required part (no `search_archive`): ~275 lines, all additive.

---

## 10. Milestones

- **M1 — archive on compaction.** `archive.py`, segment + summary + index
  write, sequence derived from the folder, crash guard, archive before reset.
  After this, the full transcript is on disk and survives compaction.
- **M2 — scroll-back.** `/history` endpoint, paged UI with scroll anchoring
  and a page cap.
- **M3 — search.** `search_archive` as a server tool, so the agent can find an
  old event by date or by text after sandboxing.
- **M4 — distillation** (separate note). Reads segments, writes the topic map
  and `memory.md`.

---

## 11. Invariants

1. A message appears in exactly one place: one segment, or `live.json`.
2. A segment is only written after its summary succeeded, so the archive has
   no holes.
3. A segment boundary is a turn boundary. No tool call is separated from its
   result.
4. Nothing in this design deletes an archived message.
5. `reset()` archives before it clears.
6. The live context is `system + latest summary + tail`. Old segments never
   enter the prompt through scroll-back or search.
7. The archive is append-only after a segment is written. A bad summary is
   recoverable from the segment; a bad segment is not recoverable at all.

---

## 12. TODO

- [ ] `miniagent/archive.py` — segment, summary, index, `next_seq()`, split
- [ ] `Compactor.compact()` — hand `older` + summary to the archive
- [ ] `Session.reset()` — archive first, then clear
- [ ] Decide: does the archive survive `--context-tokens 0`? (§8.3)
- [ ] `GET /history` — paged segments
- [ ] Page: scroll-back with position holding and a page cap
- [ ] `search_archive` server tool
- [ ] Document the layout in `README.md`

Nothing in this note is built. Nothing was modified except this file.
