# Plan: streaming scroll anchor (item 11) + "↓ latest" button

Date: 2026-12-12 (Sat)
Adds a new planned item to `2026-12-11T12-45-planned-work-priority-and-sizing.md`.
Scope: `miniagent/web/app.js` (+ a few CSS rules in the stylesheet). No
server/protocol changes.

## Problem

During response streaming, every delta does `if (nearBottom()) log.scrollTop =
log.scrollHeight`. Two failure modes fight the reader:

1. **The 120px threshold loses the race.** To disengage follow-mode the user
   must scroll up a full 120px, but the next token arrives within milliseconds
   and `nearBottom()` is still true → snapped back down.
2. **Markdown re-render moves the scroll.** Every delta re-renders the whole
   answer block (`turn.view.update(turn.raw)` replaces the DOM), which can
   clamp/reset `scrollTop` even when the user just scrolled up.

## Agreed behavior (2026-12-12, with operator)

Reading-anchor pattern instead of bottom-glue:

* Each turn starts in **follow-bottom** mode — right after sending a message
  you still watch the tail stream in.
* A deliberate **upward scroll gesture during streaming** (wheel-up, touch
  drag up, or a `scrollTop` decrease) switches the turn to **anchored** mode:
  the top line of the response stays pinned in view; new content grows below
  the viewport; never auto-scroll again for that turn.
* While anchored, a small **"↓ latest" pill** appears (fixed to the log
  container's bottom-right); one click scrolls to the tail and clears the pill.
* Turn end while anchored: leave the reader's position alone entirely.

## Implementation sketch

Per-turn state, e.g. `turn.follow = "bottom" | "anchored"` (turn object already
exists per request):

1. **Detect disengage.** A scroll listener on `log`: during an active stream
   (`busy && turn`), if `scrollTop` decreased vs last seen value → set
   `turn.follow = "anchored"`, show the pill.
2. **Re-pin on every delta.** In `streamAnswer` / `addText` / `startTyping`,
   when anchored: after `turn.view.update()`, re-apply
   `log.scrollTop = turn.box.getBoundingClientRect().top + log.scrollTop - margin`
   (re-applying matters — the markdown re-render can clamp it), clamped so it
   never pulls content *down* (never increase `scrollTop` past the reader's
   own position).
3. **Pill.** One extra element appended to the (position:relative) log
   container, hidden by default; click → `log.scrollTop = log.scrollHeight`,
   hide pill. No state change needed after that (turn is streaming or done;
   done turns don't auto-scroll anyway).
4. **Cleanup.** Reset `turn.follow` and hide the pill at `beginTurn` and on
   turn end (both `done` and error/cancel paths).

Wrinkles found in the tree while scoping:

* The `nearBottom()` snap lives in 5 places (`append`, `addText`,
  `startTyping`, `streamAnswer`, the cancelled-note path ~line 665). All
  should respect `turn.follow === "anchored"` — simplest is to route them all
  through one `maybeFollowBottom()` helper.
* `append()` is also used by transcript scroll-back / archive notices
  (2026-12-11 items). Those must keep current behavior — the anchor only
  applies while a stream is active, so gating on `busy && turn` keeps them
  safe.
* The existing scroll-back sentinel ("scroll up to load earlier messages")
  lives in the same listener area (~line 475–490); the new gesture listener
  must not interfere with it.
* Mobile (phone app): touch drag-up is the common disengage gesture — the
  `scrollTop` decrease check covers it, but test with real touch, not just
  wheel.

## Sizing and priority

* **Est. LOC:** 30–50 (up from the initial 20–30 estimate — the pill and the
  helper refactor account for the difference).
* **Priority:** quick win, same class as items 6 and 2 (Batch A) — a daily
  irritant, zero external deps, low risk.
* **Testing:** manual repro — stream a long answer, scroll up mid-stream
  (expect: stays put, pill appears, response top line visible), scroll down
  manually (expect: no yank, pill clears), click pill during stream (expect:
  snap to tail, pill hides). Re-check scroll-back/sentinel behavior and the
  phone app touch case.

## Status

**Implemented and verified 2026-12-12.** Shipped in two commits:
`002772e` (v1) and `bf62e72` (fixes after real-world testing). Registered in
the master plan as item 11.

### Deviations from the sketch above

The design this doc proposed had three flaws that only showed up in use; the
fix commit corrects all three, and this section records what actually shipped
so the doc stays truthful:

1. **Anchor is the reader's `scrollTop`, not `turn.box.offsetTop`.** The
   original sketch (and v1) re-applied the answer bubble's top after every
   re-render. In practice that dragged a reader who had scrolled up into the
   conversation back down to the answer's top — reported as "keeps dragging me
   back down". The anchor now records the reader's own offset at anchor time,
   keeps it current as they read, and restores exactly that (clamped).
2. **Anchoring is synchronous with the gesture.** The scroll event fires after
   the fact, so a fast delta could still win the race (the original complaint).
   Upward `wheel` and touch-drag listeners now anchor immediately.
3. **`resync()` preserves position.** The redraw path always snapped to the
   tail; a dropped-connection resync mid-stream yanked a reading reader down.
   It now only snaps when the reader was already at the bottom.

The "↓ latest" pill shipped as specified, as a static element in
`index.html` (not appended to `#log`, which is a flex column of messages),
with the shell cache bumped to `v7` so PWA clients pick it up.

Still unverified: real-device touch behavior (the plan's own caveat).