"""Fitting a long conversation back into the model's context window.

Every turn resends the whole transcript, so a conversation long enough hits a
wall that is not a bug in any one request: the request itself becomes too big.
The model server refuses it, and nothing in the session can make it smaller —
the transcript only grows.

The fix is what a person does with a long meeting: write down what mattered and
carry the notes instead of the recording. When the transcript passes a fraction
of the window (80% by default) the older part of it is handed to the model once
more, with instructions to rewrite it as a briefing, and the result replaces
those messages. The recent tail stays verbatim, because the model needs to see
the conversation it is actually in the middle of.

Four properties this keeps, because losing any one of them loses the chat:

* **The system message survives.** It is the policy, the date and the tool
  rules; a summary is not a substitute for it.
* **A tool call is never split from its result.** A `tool` message without the
  assistant call that asked for it is a transcript no server accepts, so the
  tail is cut on a `user` message — the only boundary that is always safe.
* **A failed summary changes nothing.** If the summariser errors, the
  transcript is left exactly as it was and the error is reported.
* **It cannot itself overflow.** The briefing request is capped in characters,
  so summarising a too-big transcript is not a second too-big request.

What it costs is one extra model call; what it loses is detail the model was
unlikely to need again. Both are decisions made here rather than in the loop,
so the loop keeps knowing nothing about context windows.

Two smaller properties keep the notes from drifting:

* **A summary is only ever a summary of new messages.** Each compaction
  summarises the chunk it drops and nothing else — never a previous summary —
  so summarising-a-summary cannot compound whatever the first pass got wrong.
  The context carries the *latest* summary only (the deliberate latest-only
  policy); earlier summaries live on under `summaries/` and in their sealed
  segments, and a `summary_mode` field on each index line records the policy
  so a future switch to cumulative summaries is self-describing.
* **The dropped messages are archived before they are dropped.** When an
  archive is attached, the segment is written after the summary succeeds and
  before the transcript is replaced (`archive.py`). A failed write raises, so
  a compaction that did not record its messages does not happen.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any

from .archive import Archive
from .harness import content_chars, content_pieces, estimate_tokens
from .providers import Provider
from .tokenizer import Counter, counter_for

# The window to plan against when nothing more specific is configured. A user
# row's `maxContext: "max"` asks the endpoint at session start instead
# (`providers.model_context`): the window the model is loaded/served with where
# the server reports it, falling back to the model's trained spec. Set this
# with `--context-tokens` (or MINIAGENT_CONTEXT_TOKENS); 0 turns compaction off.
DEFAULT_CONTEXT_TOKENS = 262144

# Compact at 80%: enough headroom that the next turn's tool output, plus the
# answer, still fits before anything is refused.
COMPACT_AT = 0.8

# Messages kept verbatim. Enough that the model still sees the exchange it is
# answering and the one before it, not a summary of them.
KEEP_TAIL = 8

# Per-message cap in the briefing request. Tool results are most of a long
# transcript; the point of summarising is that their bulk does not need to be
# read again at full length.
PER_MESSAGE_CHARS = 4000

# What replaces the compacted messages, so the model (and the person reading
# the log) can tell a summary from something the user actually said.
SUMMARY_HEADER = "[summary of the earlier conversation — those messages were compacted]\n\n"


def is_summary(message: dict) -> bool:
    """Is this message one of this module's summaries, not something said?

    The header is the marker, so a summary is recognisable in a transcript
    restored from disk with nothing extra stored beside it.
    """
    content = message.get("content")
    return (message.get("role") == "user"
            and isinstance(content, str)
            and content.startswith(SUMMARY_HEADER))


INSTRUCTION = (
    "You are compacting a long working conversation so it can continue with "
    "less context. Rewrite the transcript below as a briefing for the "
    "assistant that will continue this work.\n\n"
    "Keep: the goal; decisions and their reasons; facts established (paths, "
    "names, commands, versions, numbers, conclusions); what was tried and "
    "failed; the current state of the work; what is still open. Drop: "
    "pleasantries, repetition, and raw tool output that no longer matters.\n\n"
    "Write terse notes under short headings. No preamble and no closing "
    "remark. Do not ask questions. Copy identifiers verbatim."
)


@dataclass(frozen=True)
class Compaction:
    """What one compaction did, for the event stream and the log."""

    before: int  # messages before
    after: int  # messages after
    tokens_before: int
    tokens_after: int
    summary_chars: int
    # The archive segment this compaction wrote, when one is attached. The
    # event carries it so a client, or the log, can say where the dropped
    # messages went.
    segment: int | None = None

    def as_event(self) -> dict[str, Any]:
        return {
            "before": self.before,
            "after": self.after,
            "tokens_before": self.tokens_before,
            "tokens_after": self.tokens_after,
            "summary_chars": self.summary_chars,
            "segment": self.segment,
        }

    @property
    def line(self) -> str:
        return (f"{self.before} messages ~{self.tokens_before:,} tokens → "
                f"{self.after} messages ~{self.tokens_after:,} tokens")


class Compactor:
    """Summarises a conversation's older messages when it gets too long.

    It holds a provider and a budget, and nothing else — no session, no agent.
    `compact()` takes the message list it is given and rewrites it in place, so
    the same object works for the server's one session and for any chat a
    future registry keeps on the side.
    """

    def __init__(self, provider: Provider,
                 limit_tokens: int = DEFAULT_CONTEXT_TOKENS,
                 threshold: float = COMPACT_AT,
                 keep_tail: int = KEEP_TAIL,
                 archive: Archive | None = None,
                 overhead_tokens: int = 0,
                 counter: Counter | None = None) -> None:
        self.provider = provider
        self.limit_tokens = limit_tokens
        self.threshold = threshold
        self.keep_tail = keep_tail
        # Tokens that travel with every request but never live in `messages`
        # — the tool schemas. The trigger measures them (they are part of what
        # the model is sent), so the after-count adds them too and the
        # before/after figures stay comparable. 0 for a caller with no
        # toolbox; the estimate is then simply a little low, as it always was.
        self.overhead_tokens = overhead_tokens
        # Same rule as `Agent.context_report`, so the two numbers agree. It is
        # derived from the provider when a caller does not pass one in.
        self.counter = counter or counter_for(getattr(provider, "model", None))
        # Optional on purpose: a caller that never asked for a context budget
        # should not start writing files, and a test needs no directory.
        self.archive = archive

    @property
    def trigger_tokens(self) -> int:
        """The size at which a transcript is compacted."""
        return int(self.limit_tokens * self.threshold)

    def needed(self, tokens: int) -> bool:
        """Is this transcript past the point where it should be summarised?"""
        return self.limit_tokens > 0 and tokens >= self.trigger_tokens

    def compact(self, messages: list[dict], tokens_before: int = 0) -> Compaction | None:
        """Replace everything but the recent tail with a summary, in place.

        Returns `None` when there is nothing worth doing — a transcript that is
        all system prompt and tail has no middle to summarise, and a summary
        that saves nothing is only a cost.
        """
        system: list[dict] = []
        body = messages
        if messages and messages[0].get("role") == "system":
            system, body = messages[:1], messages[1:]

        cut = self._tail_start(body)
        if cut is None:
            return None
        older, tail = body[:cut], body[cut:]

        # Summaries are context-only and never re-summarised. This pass
        # summarises the dropped chunk alone (incremental); the rebuild puts
        # only the newest summary on the wire. Earlier summaries live on under
        # `summaries/` and in their sealed segments — dropped from the context
        # here, which is the deliberate latest-only policy (see the design
        # note). They are never re-summarised, so drift cannot compound.
        dropped = [message for message in older if not is_summary(message)]
        if not dropped:
            # Nothing new to write notes about. Compaction would only cost a
            # call to restate the summaries already on the wire, so leave it
            # be.
            return None

        summary = self._summarise(system + dropped)
        # Before the transcript loses these messages, put them on disk. If this
        # raises, `compact()` raises, the session reports it, and the transcript
        # is untouched — the archive cannot end up with a hole.
        segment: int | None = None
        if self.archive is not None:
            entry = self.archive.write_segment(dropped, summary)
            segment = entry["seq"] if entry else None

        before = len(messages)
        tokens_before = tokens_before or _estimate(messages, self.counter,
                                                   self.overhead_tokens)
        # Latest summary only: the new summary replaces every earlier one on
        # the wire. Earlier summaries continue in `summaries/NNNN.md` and
        # their sealed segments; they are not re-added here.
        messages[:] = (system + [{"role": "user",
                                  "content": SUMMARY_HEADER + summary,
                                  "time": time.time()}] + tail)
        return Compaction(
            before=before,
            after=len(messages),
            tokens_before=tokens_before,
            tokens_after=_estimate(messages, self.counter, self.overhead_tokens),
            summary_chars=len(summary),
            segment=segment,
        )

    # -- internals ---------------------------------------------------------- #

    def _tail_start(self, body: list[dict]) -> int | None:
        """Where the kept tail begins: a `user` message, or nothing to keep.

        Searching *forward* from the target index rather than backward is what
        keeps a tool result with the call that produced it. If no user message
        follows the target, nothing is worth cutting.
        """
        if not body:
            return None
        cut = max(len(body) - self.keep_tail, 0)
        while cut < len(body) and body[cut].get("role") != "user":
            cut += 1
        return cut if 0 < cut < len(body) else None

    def _summarise(self, messages: list[dict]) -> str:
        """One model call, no tools: rewrite the transcript as a briefing."""
        budget = max(4_000, self.limit_tokens * 2)
        briefing = _render(messages, PER_MESSAGE_CHARS, budget)
        reply = self.provider.complete(
            [
                {"role": "system", "content": INSTRUCTION},
                {"role": "user", "content": briefing},
            ],
            [],
        )
        # A thinking model may put the whole summary in its reasoning channel.
        text = (reply.content or reply.reasoning or "").strip()
        if not text:
            raise RuntimeError("the model returned an empty summary")
        return text


# --------------------------------------------------------------------------- #
# Rendering a transcript for the summariser
# --------------------------------------------------------------------------- #


def _estimate(messages: list[dict], counter: Counter | None = None,
              overhead_tokens: int = 0) -> int:
    """A token count of a message list, using the harness's own rule.

    Counts the same things the trigger measures — `Agent.context_report` sums
    message content, tool-call arguments and the tool schemas — so a
    compaction's before/after figures are comparable with the number that
    fired it. `overhead_tokens` covers the schemas, which travel with every
    request but never live in `messages`.

    Without a counter, or with one that fell back, the character total is
    summed first and converted once — the original behavior, unchanged.
    """
    if counter is None or not counter.exact:
        chars = sum(content_chars(message.get("content")) for message in messages)
        for message in messages:
            for call in message.get("tool_calls") or []:
                chars += len(json.dumps(call["function"]))
        return estimate_tokens(chars) + overhead_tokens

    total = overhead_tokens
    for message in messages:
        content = message.get("content")
        total += counter.measure(content_pieces(content), content_chars(content))
        for call in message.get("tool_calls") or []:
            total += counter.count(json.dumps(call["function"]))
    return total


def _render(messages: list[dict], per_message: int, budget: int) -> str:
    """The transcript as plain text, within `budget` characters."""
    blocks = [_block(message, per_message) for message in messages]
    if sum(len(block) + 2 for block in blocks) <= budget:
        return "\n\n".join(blocks)

    # Over budget: keep the opening (the goal usually lives there) and as much
    # of the recent past as fits. The middle is what a summary can lose.
    kept = [blocks[0]]
    used = len(blocks[0]) + 2
    for block in reversed(blocks[1:]):
        if used + len(block) + 2 > budget:
            break
        kept.insert(1, block)
        used += len(block) + 2
    if len(kept) < len(blocks):
        kept.insert(1, f"--- {len(blocks) - len(kept)} messages omitted ---")
    return "\n\n".join(kept)


def _block(message: dict, limit: int) -> str:
    """One message as a labelled block, truncated to `limit` characters."""
    text = _content_text(message.get("content"))
    if len(text) > limit:
        text = f"{text[:limit]}… ({len(text) - limit:,} more characters)"
    lines = [f"--- {message.get('role') or '?'} ---"]
    if text:
        lines.append(text)
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = str(function.get("arguments") or "")
        if len(arguments) > 600:
            arguments = f"{arguments[:600]}…"
        lines.append(f"(called {function.get('name') or '?'} {arguments})")
    return "\n".join(lines)


def _content_text(content: Any) -> str:
    """A message body as text: attachments become a one-line marker."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            parts.append(str(part.get("text") or ""))
        elif kind == "image":
            parts.append("[an image was attached here]")
        elif kind == "file":
            parts.append(f"[a document was attached here: {part.get('name') or 'file'}]")
    return "\n".join(parts)


__all__ = ["COMPACT_AT", "Compaction", "Compactor", "DEFAULT_CONTEXT_TOKENS",
           "KEEP_TAIL", "PER_MESSAGE_CHARS", "SUMMARY_HEADER", "is_summary"]
