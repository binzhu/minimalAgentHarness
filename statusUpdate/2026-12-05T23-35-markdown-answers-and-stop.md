# Status Update — markdown answers, and stopping a turn that is already answering

**Date:** 2026-12-05 21:13 – 23:35
**Repo:** `~/diyAgentHarness` (branch `main`)
**Status:** implemented and committed (`49fa48e`). Answers are rendered as markdown by a
hand-written, DOM-only renderer; a turn can be stopped from the page, and the
transcript a stop leaves behind is always one the next request is accepted for.
Verified with a fake provider, with probes of the LAN Ollama
(`10.20.30.99:11434`, v0.40.19, `gemma4:12b`) and end to end through
`Agent.run` against it. The page was not opened in a browser (no Chrome on this
machine).
Previous note: `statusUpdate/2026-12-04T22-37-search-and-browsing-tools.md`.

---

## 1. The trigger

Two things about the chat window:

1. An answer was plain text in a `pre-wrap` bubble. A model that wrote headings,
   lists, a table or a code block got all of that flattened into one paragraph,
   and there was no way to copy an answer.
2. A long local answer had no way out. `Agent.run()` was one blocking call on
   the turn thread, `stop_reason` had only three values, and there was no route,
   no flag and no provider parameter that could end a turn early. The only exits
   were the step budget and a provider error — both of which also roll the turn
   back, so they were the opposite of what a stop button needs.

## 2. Decisions

### 2.1 Markdown is rendered into DOM, not into HTML

`miniagent/web/markdown.js` (562 lines, ~17.5 KB / 5.3 KB gzip) is a small
renderer, not a parser library. It never touches `innerHTML`: every character of
model output becomes a text node, so a message cannot become markup, a script or
a same-origin POST. That is the page's existing promise, kept while it draws
headings, paragraphs, nested ordered/unordered and task lists, blockquotes,
rules, tables (in a scroll wrapper), fenced code with a language label and a
copy button, inline code, links and images. Each answer gets a copy button above
it; `copyText` uses the clipboard API in a secure context and a hidden textarea
otherwise, because this page is usually opened over plain http on a LAN.

`marked` + `DOMPurify` would have been the mainstream choice and roughly
line-neutral, but it is two dependencies, a sanitizer to configure and a build
or vendoring step for a subset of markdown a chat actually uses. The renderer is
17 KB and is itself the security boundary.

### 2.2 The answer is one markdown document per turn

A turn can span several model steps, and each step streams its own fragment. The
page accumulates the whole turn in `turn.raw` and re-renders it on every delta
(`MarkdownView.create` returns `{node, update}`), inserting a blank line at a
step boundary so the last line of one step cannot become the first paragraph of
the next. Re-rendering replaces the DOM, which resets scroll, so the page
follows the bottom only if the reader was already there. The copy button takes
a function, so it copies what is on screen now — including a stream that has not
finished.

Tool output is not markdown (it is a command's stdout), so it stays in a `<pre>`
with its own copy button.

### 2.3 Cancel is a polled callable, not a thread kill

`Agent.run(..., cancel=...)` takes a `Callable[[], bool]` and polls it twice:
once at the top of each step, and once per event inside
`OpenAICompatibleProvider._streamed`. The session passes
`self._cancel.is_set`, a `threading.Event` it clears in `start_turn`, so a stop
that lands just after a turn ends cannot end the next one. Nothing raises
`SystemExit`, nothing kills a thread, and the tool loop needs no changes.

Breaking out of the read loop leaves the `with urlopen(...)` block, which closes
the response. That is the only "stop generating" signal an OpenAI-compatible
server has, and it is best effort on the server's side. The harness does not
depend on it — the loop stops either way.

### 2.4 A cancelled turn is kept, not rolled back

A turn that ends without an answer is normally removed whole (the rollback
invariant: an assistant message with `tool_calls` and no matching results is a
transcript the next request is rejected for). A cancelled turn is the exception:
the text the model already produced stays, so the next message continues from it
instead of asking the question again.

That changes what `turn_end.ok` means. It is now "what the page drew is what the
transcript holds" rather than "the model finished": `True` for a cancelled turn,
because the page must not re-read and wipe the partial answer it is showing.

### 2.5 Half a tool call is dropped

If the stop lands while the model is assembling `tool_calls`, the stream is cut
mid-JSON. The text is kept; the calls are discarded in the provider
(`calls.clear()`) and again in the harness (the `tool_calls` key is removed, and
the message is removed entirely if it has no content either). An unfinished call
is not executable now, and a call without results would poison the next request.

### 2.6 An empty assistant message is not a message

This was a real bug, not a precaution. After a stop that landed before the first
token, the provider returned `content: None`, the harness appended it anyway,
and — because a cancelled turn is kept — the next request replayed it. Ollama
answers such a message with **HTTP 400 `invalid message content type: <nil>`**,
which the page shows as "Model provider failed."; every later message failed the
same way because the transcript is persisted per turn and kept replaying it. The
running server's own log (`.miniagent/server.log`, lines 481–485) shows the
repeated 400.

Probes of Ollama 0.40.19 separated the possible causes:

- abandon a streamed request mid-generation, then request again: the new request
  succeeds in 0.8 s (1.1 s when abandoned before the first token) — the server is
  not stuck and nothing is queued behind the abandoned generation;
- `content: null` with no tool calls → 400; `content: ""` → accepted;
  `content: null` *with* `tool_calls` → accepted (the normal tool-call shape).

So the harness now computes `stored = content or tool_calls` before appending and
does not store a reply with neither. A model that answered only in its reasoning
channel is the exception: that text is real (the loop already returns it as the
answer), so it becomes the content instead of `null`. At the post-answer cancel
check, a reply with no content is popped, so a stop leaves the transcript ending
on the user's message.

### 2.7 Old transcripts heal on the way out

`_wire_messages()` drops any assistant message with no content and no tool calls.
That is the seam every request goes through, so a conversation already stored
with the poison message recovers on its next message — no `/reset`, and the file
is not rewritten.

### 2.8 The page stops promising more text

`stop(reason="cancelled")` removes the typing dots and appends a `.note` inside
the bubble: "response was stopped". The turn is flagged `stopped` so `turn_end`
keeps a bubble that has no text (it used to be removed as an empty box) and
stamps it. The note is drawn, not transcript, so a reload shows the answer
alone.

### 2.9 The button follows the pill

`setBusy()` no longer touches the button; a small `showStop(value)` runs wherever
the state pill changes. `start` (working) shows it, `turn_end`/`reset`/`shutdown`
hide it, and `resync` follows the server's `busy` flag — so an uploading file or
a rejected request no longer offers a stop button. The click disables it until
`turn_end`, so "stopping…" cannot be clicked twice.

The control is the media-player mark: a 2.3 rem ghost square (same border as
📎/📷) holding a solid `#e5484d` square drawn in `::before`, with no text, so it
carries `aria-label="stop this response"`. Because `display: grid` beats the UA
sheet's `[hidden] { display: none }`, `button.stop[hidden]` is re-asserted — the
first version showed the square on load.

### 2.10 `/stop` takes no lease

Ending a turn is not running one. Any window showing the conversation may stop
its answer — every window is a viewer of one server-side conversation, and send
is disabled in both while a turn runs. The route is idempotent and always answers
202: the click and the turn's own ending race, so a stop after the answer is a
no-op (`{"ok": true, "stopping": false}`), not a 409 or a 400. Operator (bearer)
clients still prove their lease, exactly like `/turn`.

## 3. Changes

| File | Change |
| --- | --- |
| `miniagent/web/markdown.js` | New. DOM-only markdown renderer (`MarkdownView.create/render/copyButton/copyText`): headings, lists, tasks, quotes, rules, tables, fenced code with per-block copy, inline code, links, images; per-message copy; clipboard fallback for plain http. |
| `miniagent/web/app.js` | Answers drawn as markdown (`markdownBlob`, `streamAnswer` re-rendering `turn.raw` with step breaks); tool results get a copy button; `stop` ref and click handler; `showStop()` tied to the working pill; `stop` replaces the dots with "response was stopped"; `turn.stopped` keeps a textless bubble; `cancelled` handling in `turn_end`. |
| `miniagent/web/index.html` | Markdown, code-block and copy-button styles; `<script src="/markdown.js">`; `#stop` as an empty square button with `aria-label`; `button.stop` styled as a red `::before` square plus `[hidden]` re-assertion. |
| `miniagent/web/sw.js` | Shell cache `v5` → `v6`, `/markdown.js` added to `SHELL`. |
| `miniagent/providers.py` | `cancel` parameter on the `Provider` protocol and `complete`; `_streamed` polls it per event, closes the response on break, drops partial tool calls; buffered path documented as uninterruptible. |
| `miniagent/harness.py` | `run(..., cancel=)`; step-top and post-answer cancel checks; `_stopped()` shared by cancel and `max_steps`; `stop_reason` gains `cancelled`; empty replies are not stored, reasoning-only answers become content; `_wire_messages()` skips empty assistant messages so stored transcripts heal. |
| `miniagent/session.py` | `_cancel` event, cleared per turn; `stop_turn()` (idempotent); cancelled turns kept instead of rolled back; `turn_end.ok` = screen matches transcript. |
| `miniagent/server.py` | `POST /stop` → `session.stop_turn()`, 202, no lease for cookie clients. |

## 4. Verification

- `node --check miniagent/web/app.js` and `miniagent/web/markdown.js` — ok.
- `python3 -m compileall -q miniagent`; importing `harness`, `providers`,
  `session`, `server` — ok.
- Fake-provider script (`/tmp/harness_probe.py`, no repo test suite exists):
  1. stop before the first token → transcript `[system, user]`, no assistant;
  2. stop after some text → partial text kept, no `tool_calls`;
  3. stop on a tool-call step → nothing of that step kept;
  4. reasoning-only answer → content is the reasoning text;
  5. a transcript already holding `content: null` → the provider never sees it;
  6. `Session` end to end → `stop_turn()` returns `stopping: true`, the turn ends,
     `turn_end` is `ok: true / cancelled`, and a second `stop_turn()` returns
     `stopping: false`.
- Ollama 0.40.19 probes: abort-then-request succeeds (0.8–1.1 s); `content: null`
  alone → HTTP 400; `content: ""` and `content: null` + `tool_calls` → accepted.
- End to end against the LAN Ollama with the real provider: stopped a 600-word
  request mid-generation (`cancelled`), then the next turn returned
  `final_answer "ready"` in 2.7 s with `error=None`, and every assistant message
  on the wire had content or tool calls.

## 5. Limits / open items

- **No browser check.** The markdown layout, the square button, the
  hidden-until-working behaviour and the in-bubble note were reasoned from the
  code, not seen.
- **The markdown subset is deliberate.** No setext headings, autolinks,
  reference links, raw HTML passthrough or syntax highlighting in code blocks.
  The renderer has no unit tests; `node --check` only proves it parses.
- **The model server may keep computing.** Closing the socket is the only signal
  available; Ollama has no cancel endpoint. The turn ends in this app either way.
- **Long tools defer the stop.** Cancellation is polled between model requests, so
  a slow tool (browser, large command) runs to completion first.
- **Buffered providers only stop after their one request.** `/stop` is recorded,
  but the answer still arrives in full and is then marked cancelled.
- **A tool call that already ran is kept.** A stop after tool results leaves an
  assistant `tool_calls` + tool results at the end of the transcript; the next
  request adds a user message after it. Ollama accepts that here, but it is worth
  re-checking against a stricter backend.
- **A reasoning-only turn shows its thinking as the answer on reload** once it is
  stored as content; the live page shows it under the `thinking` disclosure.
- **The real provider error stays in stderr.** The page still says "Model
  provider failed."; the `provider error: ...` line in the server log names the
  cause.
- Steering (injecting a message at a step boundary) remains unimplemented; this
  only ends turns.
