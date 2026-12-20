"""The agent harness and the agent loop.

Terminology, since the two get used interchangeably:

* **Agent loop** — the control flow. Ask the model -> it may request tools ->
  run them -> feed results back -> ask again -> stop when it answers.
* **Harness** — everything *around* the loop that makes it usable: the system
  prompt, the message history, tool dispatch, stopping conditions, error
  handling, and observability (events you can print or log).
* **Model** — the policy. It only proposes; the harness decides what happens.

The loop below is deliberately small. Most production agents are this, plus
retries, streaming, persistence, sub-agents, and cost accounting.
"""

from __future__ import annotations

import json
import posixpath
import sys
import time
from dataclasses import dataclass, field
from math import ceil
from typing import Any, Callable

from ..config import DEFAULT_MAX_STEPS
from ..log import log
from .providers import AssistantMessage, Provider, ProviderError
from .suggestions import extract_suggestions
from .tokenizer import IMAGE_TOKENS, counter_for
from .tools import Toolbox


# What a summary message starts with, so a person reading a stored transcript
# can tell it from something the user said. Defined here because the harness
# composes the message the model receives; `compaction.py` re-exports it.
SUMMARY_HEADER = "[summary of the earlier conversation — those messages were compacted]\n\n"


# Doom-loop ladder thresholds, on the count of identical (name, arguments)
# tool calls the model has re-issued after seeing the previous result.
# OpenRouter's tested defaults: warn from the 2nd repeat, block at the 3rd,
# and end the turn at the 6th. The "warn" step is every count below the block
# threshold, so it needs no constant of its own.
LADDOOM_BLOCK_AT = 3
LADDOOM_STOP_AT = 6

# Per-turn soft budget: when the count of calls to one tool name reaches
# exactly this number in a turn, a labelled system note is injected into the
# transcript before that call runs. Soft by design — the call still executes,
# the note is injected once per tool per turn, and nothing is blocked or
# stopped here (the doom-loop ladder above owns the hard stops).
SOFT_BUDGET_AT = 10
SOFT_BUDGET_NOTE = (
    "SYSTEM NOTE: you have made {count} calls to {name} this turn. "
    "You are likely re-searching things you've already ruled out. "
    "Consolidate what you know and answer, or make a clearly different call."
)

# Argument keys whose string values are workspace-relative paths, so the
# doom-loop signature canonicalizes them the way Toolbox._resolve does:
# "src/app.py" and "./src/app.py" name the same file and must count as the
# same call.
PATH_ARGUMENT_KEYS = frozenset({"path", "plan_path"})


def _canonical_path(value: str) -> str:
    """Collapse a leading "./" and normalize, matching Toolbox._resolve.

    Pure string canonicalization: no filesystem access. "src/app.py" and
    "./src/app.py" both become "src/app.py".
    """
    if value.startswith("./"):
        value = value[2:]
    return posixpath.normpath(value)


def _canonical_arguments(name: str, arguments: str) -> str:
    """A signature-only canonical form of a tool call's raw arguments.

    Parses the arguments as JSON and, when they parse, sorts dict keys
    recursively and normalizes known path-bearing arguments with posixpath,
    then re-serializes deterministically. On any parse failure the raw string
    is returned untouched: a malformed-arguments call is still one distinct
    signature, and this must never raise — it runs on every dispatch. The
    tool itself always receives the ORIGINAL string; this is only for the
    streak counter.
    """
    try:
        parsed = json.loads(arguments)
    except (ValueError, TypeError):
        return arguments

    def canon(node: Any, key: str | None = None) -> Any:
        if isinstance(node, dict):
            return {k: canon(v, k) for k, v in node.items()}
        if isinstance(node, list):
            return [canon(item) for item in node]
        if isinstance(node, str) and key in PATH_ARGUMENT_KEYS:
            return _canonical_path(node)
        return node

    canonical = canon(parsed)
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def estimate_tokens(chars: int) -> int:
    """~4 characters per token, the usual rule of thumb for prose and code.

    This is the fallback, not the only rule: `tokenizer.Counter` uses the
    model's own tokenizer when `tiktoken` is installed and the model is mapped,
    and lands here for every other model. A number built this way is an
    estimate, and `/context` says so rather than presenting it as exact.
    """
    return ceil(chars / 4)


# What one image is charged against the context report. An image is neither
# prose nor code — a vision encoder turns it into a fixed grid of patches — so
# there are no characters to count. 4096 is a nominal 1024 tokens, in the range
# a 1568px image costs on the models this harness talks to.
IMAGE_CHARS = 4096


def content_chars(content: Any) -> int:
    """Characters in a message body, whether it is text or a list of parts."""
    if isinstance(content, str):
        return len(content)
    if not isinstance(content, list):
        return 0
    total = 0
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            total += len(str(part.get("text") or ""))
        elif part.get("type") == "image":
            total += IMAGE_CHARS
        elif part.get("type") == "file":
            # A document was measured when it was uploaded: its text pages cost
            # their characters, its raster pages cost what an image costs.
            total += int(part.get("chars") or 0)
            total += int(part.get("raster") or 0) * IMAGE_CHARS
    return total


def content_pieces(content: Any) -> list[str | int]:
    """What a message body contributes to a token count, piece by piece.

    Text stays text, because that is what a tokenizer needs. Images and the
    raster pages of a document have no text to tokenize, so they contribute a
    nominal token cost instead. A document's text pages were measured at upload
    time and only their character count is stored, so they stay an estimate —
    there is no text left to count exactly.
    """
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        return []
    pieces: list[str | int] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            pieces.append(str(part.get("text") or ""))
        elif kind == "image":
            pieces.append(IMAGE_TOKENS)
        elif kind == "file":
            chars = int(part.get("chars") or 0)
            if chars:
                pieces.append(ceil(chars / 4))
            pieces.extend([IMAGE_TOKENS] * int(part.get("raster") or 0))
    return pieces


@dataclass
class ContextSection:
    """One line of the `/context` report: a kind of content and how big it is."""

    label: str
    count: int  # messages, tool schemas, tool calls — whatever this row counts
    chars: int
    # Measured, not derived from `chars`: an exact count depends on the text,
    # which is gone once it has been summed into characters.
    tokens: int


@dataclass
class ContextReport:
    """What the *next* request would send, split by where it comes from."""

    sections: list[ContextSection]
    # How `tokens` was measured: "exact: qwen4" or "estimate: chars / 4".
    source: str = "estimate: chars / 4"

    @property
    def chars(self) -> int:
        return sum(section.chars for section in self.sections)

    @property
    def tokens(self) -> int:
        return sum(section.tokens for section in self.sections)


@dataclass
class AgentResult:
    text: str
    messages: list[dict]
    steps: int
    stop_reason: str  # "final_answer" | "max_steps" | "doom_loop" | "provider_error" | "cancelled"
    error: str | None = None


@dataclass
class Agent:
    """A model + a toolbox + a loop, with guards."""

    provider: Provider
    toolbox: Toolbox
    # No default on purpose: the prompt is configuration (agents/<agent>/system_prompt.md),
    # and a built-in copy would silently drift from the file you actually edit.
    system_prompt: str
    # Text appended after the base system prompt on every request, read fresh
    # each time. The main chat uses it for the user's behavior preferences, so
    # an edit takes effect without rewriting the stored system message.
    system_prompt_extra: Callable[[], str | None] | None = None
    # Per request, appended after the conversation and never stored: the
    # date and, for an agent whose profile sets one, its step budget.
    # `miniagent.context.compose` builds the text; the caller decides which
    # snippets apply. None means "send nothing extra".
    live_context: Callable[[], str | None] | None = None
    max_steps: int = DEFAULT_MAX_STEPS
    on_event: Callable[[str, dict[str, Any]], None] | None = None
    # Resolves a stored image id to the data URL the model backend wants.
    # Optional because the plain CLI has no uploads; a message that carries an
    # image reference without it degrades to a placeholder rather than leaking
    # a filesystem id into the prompt.
    image_data: Callable[[str], str | None] | None = None
    # Expands one document reference into wire parts: text for the pages that
    # have a text layer, `image_url` parts for the pages that do not. The
    # decision was made per page at upload time, so it happens here, once, on
    # the way out, rather than being decided by whoever attached the file.
    document_parts: Callable[[dict], list[dict]] | None = None
    # The transcript. It is deliberately *not* reset between run() calls — that
    # is what makes run() one turn of a conversation rather than all of it.
    # This is the **record**: every message ever, append-only. Compaction never
    # deletes from it; it moves the two fields below instead.
    messages: list[dict] = field(default_factory=list)
    # Where the model's context begins inside `messages`. Everything before it
    # has been replaced by `summary`; the record still holds it.
    context_start: int = 0
    # The latest compaction summary, or None. It travels with every request as
    # a labelled message and is never stored in `messages` (it is synthetic).
    summary: str | None = None
    # Which chat this agent belongs to, for the doom-loop log lines. Set by
    # the session; a bare CLI agent simply logs "?".
    log_tag: str = "?"
    # Signatures already issued at least once this turn — the doom-loop ladder's
    # "the model saw the previous result" set. Re-seeded per run().
    _retried: set[tuple[str, str]] = field(default_factory=set, repr=False)
    # Calls per tool NAME this turn, for the soft budget (SOFT_BUDGET_AT).
    # Re-seeded per run(), like `_retried`.
    _name_calls: dict[str, int] = field(default_factory=dict, repr=False)

    # -- observability ------------------------------------------------------ #

    def _emit(self, event: str, **payload: Any) -> None:
        # `event` rather than `kind` so payload keys like kind="content" are free.
        if self.on_event:
            self.on_event(event, payload)

    def _on_delta(self, kind: str, text: str) -> None:
        """Handed to streaming providers: one call per fragment as it arrives.

        This is display only. The loop still waits for the completed
        AssistantMessage, because half a tool call cannot be executed.
        """
        self._emit("delta", kind=kind, text=text)

    # -- context accounting ------------------------------------------------- #

    def effective_system_prompt(self) -> str:
        """The system prompt to send: the base prompt plus any live extra."""
        base = self.system_prompt or ""
        extra = ""
        if self.system_prompt_extra is not None:
            try:
                extra = (self.system_prompt_extra() or "").strip()
            except Exception as exc:  # noqa: BLE001 - extra prompt is best effort
                log(f"system prompt extra failed: {type(exc).__name__}: {exc}")
                extra = ""
        if not extra:
            return base
        return base.rstrip() + "\n\n" + extra

    def context_messages(self) -> list[dict]:
        """What the next request carries: system + summary + the window.

        `messages` is the record and is never trimmed; this is the derived
        view the model sees. `context_start` is always at least 1 once the
        system message exists, so the system is sent exactly once. The system
        message is rebuilt from the base prompt plus any live extra each time.
        """
        messages = self.messages
        head = [{"role": "system", "content": self.effective_system_prompt()}]
        if messages and messages[0].get("role") == "system":
            start = max(1, min(self.context_start, len(messages)))
        else:
            start = max(0, min(self.context_start, len(messages)))
        window = messages[start:]
        # A failed turn stays in the transcript but never reaches the model:
        # its messages are flagged when the turn
        # errors and every consumer of the window — the wire, the context
        # report, the compaction trigger — derives from this list.
        window = [message for message in window if not message.get("failed")]
        if self.summary:
            return head + [{"role": "user",
                            "content": SUMMARY_HEADER + self.summary}] + window
        return head + window

    def context_report(self) -> ContextReport:
        """Where the next request's context goes, one section at a time.

        Counted in characters, because characters are exact; the token figure
        built on top of them is the estimate. Empty sections stay in the report:
        after a long session, "tool results: 0" is part of the answer.
        """
        # Report the prompt the *next* request would carry, live context
        # included — it travels with the request even though it is not stored.
        counter = counter_for(getattr(self.provider, "model", None))
        sizes = {"system": 0, "live_context": 0, "summary": 0, "user": 0,
                 "assistant": 0, "tool_calls": 0, "tool": 0}
        counts = dict.fromkeys(sizes, 0)
        # The text of each section, kept beside its character count: an exact
        # token count needs the text, not the sum of its lengths.
        pieces: dict[str, list[str | int]] = {key: [] for key in sizes}

        for index, message in enumerate(self.context_messages()):
            if self.summary and index == 1:
                # The synthetic summary heading, counted on its own row so the
                # total still adds up and "user messages" means what a person
                # typed.
                content = message.get("content") or ""
                sizes["summary"] += content_chars(content)
                counts["summary"] += 1
                pieces["summary"].extend(content_pieces(content))
                continue
            role = message.get("role")
            content = message.get("content") or ""
            if role in sizes:
                sizes[role] += content_chars(content)
                counts[role] += 1
                pieces[role].extend(content_pieces(content))
            # Tool calls are prompt too: the model needs the name and the raw
            # arguments it sent, even though they are not the message content.
            for call in message.get("tool_calls") or []:
                text = json.dumps(call["function"])
                sizes["tool_calls"] += len(text)
                counts["tool_calls"] += 1
                pieces["tool_calls"].append(text)

        # The trailing message `_wire_messages` adds. It is not in `messages`,
        # so it is counted here, once, and never grows with the transcript.
        live = self.live_context() if self.live_context is not None else None
        if live:
            sizes["live_context"] = len(live)
            counts["live_context"] = 1
            pieces["live_context"].append(live)

        # A fresh agent has no system message yet — run() seeds it on the first
        # turn — so report the prompt that is about to be sent.
        if not counts["system"]:
            prompt = self.effective_system_prompt()
            sizes["system"] = len(prompt)
            counts["system"] = 1
            pieces["system"].append(prompt)

        # Tool schemas never live in `messages`, but they travel with every
        # request, so they are part of what a turn costs.
        schemas = self.toolbox.schemas()
        schema_text = json.dumps(schemas)
        sizes["schemas"] = len(schema_text)
        counts["schemas"] = len(schemas)
        pieces["schemas"] = [schema_text]

        def section(label: str, key: str) -> ContextSection:
            return ContextSection(label, counts[key], sizes[key],
                                  counter.measure(pieces[key], sizes[key]))

        return ContextReport([
            section("system prompt", "system"),
            section("live context", "live_context"),
            section("summary", "summary"),
            section("tool schemas", "schemas"),
            section("user messages", "user"),
            section("assistant messages", "assistant"),
            section("assistant tool calls", "tool_calls"),
            section("tool results", "tool"),
        ], source=counter.label)

    # -- the loop ----------------------------------------------------------- #

    def _wire_messages(self) -> list[dict]:
        """The transcript in the shape the provider has to receive.

        Image references become data URLs here and only here. Copying the
        messages is what keeps the transcript itself free of megabytes of
        base64, and the store caches the encoding, so a multi-step turn does
        not pay for it once per step.
        """
        wire: list[dict] = []
        for message in self.context_messages():
            # `time` is for the transcript and the UI; the model must never see
            # a field its API does not define. `reasoning` is stored for the
            # page to replay but is never sent back: providers treat the
            # thinking channel as output-only.
            # `name` on a tool message is display-only (the page labels the
            # bubble); no provider defines a name field there.
            role = message.get("role")
            # `scheduled` is display-only too: the page draws the message in
            # its own box; no provider defines that field.
            clean = {key: value for key, value in message.items()
                     if key not in ("time", "reasoning", "scheduled")
                     and not (key == "name" and role == "tool")}
            # An assistant message with no text and no tool calls is not a
            # message any chat endpoint takes back: Ollama answers
            # `content: null` with HTTP 400 ("invalid message content type:
            # <nil>"). Turns used to leave one behind when a stop landed
            # before the first token, so skip it here — that both keeps it
            # off the wire and heals a transcript already stored with one,
            # without losing the rest of the conversation.
            if (clean.get("role") == "assistant"
                    and not clean.get("content")
                    and not clean.get("tool_calls")):
                continue
            content = clean.get("content")
            if not isinstance(content, list):
                wire.append(clean)
                continue
            parts: list[dict] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") == "file":
                    if self.document_parts:
                        parts.extend(self.document_parts(part))
                    else:
                        parts.append({"type": "text",
                                      "text": "[an attached document is no longer "
                                              "available]"})
                    continue
                if isinstance(part, dict) and part.get("type") == "image":
                    data = None
                    if self.image_data:
                        data = self.image_data(str(part.get("id") or ""))
                    if data:
                        parts.append({"type": "image_url", "image_url": {"url": data}})
                    else:
                        parts.append({"type": "text",
                                      "text": "[an attached image is no longer available]"})
                    continue
                parts.append(part)
            wire.append({**clean, "content": parts})
        # Live context is the very last message, and only on the wire: the
        # transcript never holds text that goes stale by itself.
        if self.live_context is not None:
            live = self.live_context()
            if live:
                wire.append({"role": "user", "content": live})
        return wire

    def ensure_system_message(self) -> None:
        """Seed `messages[0]` if the transcript has no system message yet.

        Public because a caller that appends a message without running a turn
        (the scheduler delivering a reply) needs the same header. The prompt is
        never rewritten: date and budget travel separately, per request.
        """
        if not self.messages:
            self.messages = [
                {"role": "system", "content": self.effective_system_prompt()}
            ]

    def run(self, task: str, images: list[str] | None = None,
            files: list[dict] | None = None,
            reasoning_effort: str | None = None,
            cancel: Callable[[], bool] | None = None) -> AgentResult:
        """One turn. `reasoning_effort` is Qwen4's `off`/`low`/`high`/`xhigh`
        thinking level for this turn's requests; `off` skips the reasoning pass.

        `cancel` is polled between steps and inside the streaming read, so a
        turn can end early. What it already produced stays in the transcript:
        the next message continues from it rather than repeating the question.
        """
        # The conversation *is* the agent's memory: the whole list goes to the
        # provider on every turn, so the model can stay stateless. Calling run()
        # again continues this transcript instead of starting over.
        self.ensure_system_message()
        sent_at = time.time()
        if images or files:
            # A reference, not the bytes: the upload store owns those. The text
            # part is omitted rather than left empty, so an image-only message
            # is simply an image. A file part arrives already described (name,
            # pages, mode) because only the server knows how it was classified.
            content: list[dict] = []
            if task.strip():
                content.append({"type": "text", "text": task})
            content.extend({"type": "image", "id": image_id}
                           for image_id in images or [])
            content.extend(files or [])
            self.messages.append({"role": "user", "content": content,
                                  "time": sent_at})
        else:
            self.messages.append({"role": "user", "content": task,
                                  "time": sent_at})
        tools = self.toolbox.schemas()
        self._emit("start", task=task, images=list(images or []),
                   files=list(files or []), tools=self.toolbox.names,
                   time=sent_at)

        # Loop hygiene: models (especially small local ones) often repeat the
        # exact call they just made instead of reading the result. `streaks`
        # counts how many times in a row the model has issued the same
        # (name, arguments) call *after seeing the previous result*; the ladder
        # below observes at 2, blocks at 3, and stops the turn at 6. A streak
        # grows only on a retry the model made with the previous result in
        # context: several identical calls in one reply count as one, a
        # different tool in between does not reset a streak, and changing the
        # arguments resets that signature's streak.
        streaks: dict[tuple[str, str], int] = {}
        self._retried: set[tuple[str, str]] = set()
        self._name_calls: dict[str, int] = {}

        for step in range(1, self.max_steps + 1):
            # 0. A stop between steps costs nothing to honour: nothing has been
            #    asked yet, and the turn so far is already in the transcript.
            if cancel is not None and cancel():
                return self._stopped(step - 1)

            # 1. Ask the model what to do next.
            try:
                reply: AssistantMessage = self.provider.complete(
                    self._wire_messages(), tools, on_delta=self._on_delta,
                    reasoning_effort=reasoning_effort, cancel=cancel,
                )
            except ProviderError as exc:
                # The event is for the page; a failed turn is rolled back there,
                # so the server log is the durable record of why it failed.
                print(f"provider error: {exc}", file=sys.stderr, flush=True)
                self._emit("error", message=str(exc))
                return AgentResult(
                    text="", messages=self.messages, steps=step,
                    stop_reason="provider_error", error=str(exc),
                )

            # A suggestion block is scaffolding for the buttons above the
            # composer, not part of the answer: it is taken out of the reply
            # here, before the message is stored, emitted, or sent to the
            # model again on the next step. The actions themselves are only
            # emitted for the step that ends the turn (below), so a block on an
            # intermediate step cannot leave buttons for an answer that was
            # never the last word.
            reply.content, suggestions = extract_suggestions(reply.content)

            reply_message = reply.to_message()
            reply_message["time"] = time.time()
            # The thinking channel is stored with the message so a page reload
            # can show it again, but it is display-only: `context_report` and
            # the compactor count `content` only, and `_wire_messages` strips
            # it before the provider sees it.
            if reply.reasoning:
                reply_message["reasoning"] = reply.reasoning
            # A reply with no text and no tool calls is not a message. That is
            # what a stop before the first token produces; a model that
            # answered only in its reasoning channel produces a variant where
            # the text is real but on the other channel, so it is kept as the
            # content. Storing `content: null` here would make the *next*
            # request fail (Ollama: HTTP 400 "invalid message content type:
            # <nil>"), which is how a stop used to poison the conversation.
            if reply_message.get("content") is None and not reply.tool_calls:
                reply_message["content"] = reply.reasoning or ""
            stored = bool(reply_message.get("content")) or bool(reply.tool_calls)
            if stored:
                self.messages.append(reply_message)
            self._emit("assistant", step=step, content=reply.content,
                       reasoning=reply.reasoning,
                       tool_calls=[{"name": tc.name, "arguments": tc.arguments}
                                   for tc in reply.tool_calls],
                       time=reply_message["time"])

            # 1b. A stop that arrived while the model was answering. The text
            #     is kept; the tool calls are dropped, because they cannot be
            #     run now and a call without results is not a transcript any
            #     model server will accept next turn. A step that produced no
            #     answer text — only thinking, or nothing at all — leaves no
            #     message behind, so the turn stays as valid as it was.
            if cancel is not None and cancel():
                if reply.tool_calls:
                    reply_message.pop("tool_calls", None)
                if stored and not reply.content:
                    self.messages.pop()
                return self._stopped(step)

            # 2. No tool calls means the model considers itself finished.
            if not reply.tool_calls:
                # A thinking model may answer only in the reasoning channel.
                text = reply.content or reply.reasoning or ""
                # The turn ends on this answer, so its suggestions are the ones
                # that belong above the composer. A cancelled turn returned
                # above and never gets here.
                if suggestions:
                    self._emit("suggest", actions=suggestions)
                self._emit("final", step=step, content=text)
                return AgentResult(text, self.messages, step, "final_answer")

            # 3. Run every requested tool and append each result. The tool
            #    result must be tied back to its call id, or the model loses
            #    track of which answer belongs to which question.
            for index, call in enumerate(reply.tool_calls):
                # The streak signature uses the canonicalized arguments, so
                # key order and a leading "./" on a path cannot hide a repeat
                # from the ladder. The tool itself still gets the raw string.
                signature = (call.name,
                             _canonical_arguments(call.name, call.arguments))
                # Per-turn soft budget: count every dispatch by tool NAME,
                # including blocked ones. At exactly SOFT_BUDGET_AT, inject a
                # labelled note into the transcript before the call runs —
                # once per tool per turn, and the call always runs.
                name_count = self._name_calls.get(call.name, 0) + 1
                self._name_calls[call.name] = name_count
                if name_count == SOFT_BUDGET_AT:
                    # Labelled like the summary header, so a page reading the
                    # transcript can tell it from what the user or the model
                    # said.
                    self.messages.append({
                        "role": "user",
                        "content": SOFT_BUDGET_NOTE.format(
                            count=name_count, name=call.name),
                        "time": time.time(),
                    })
                if signature not in self._retried:
                    # First (or first-after-a-change) issue of this call this
                    # turn: run it and seed the streak at 1.
                    self._retried.add(signature)
                    streaks[signature] = 1
                    result = self.toolbox.call(call.name, call.arguments)
                else:
                    # The model saw this call's previous result and issued it
                    # again. The ladder decides what happens.
                    count = streaks[signature] + 1
                    streaks[signature] = count
                    action = None
                    if count >= LADDOOM_STOP_AT:
                        action = "stop"
                        result = (
                            f"ERROR: the harness ended the turn: you have called "
                            f"{call.name} with these exact arguments {count} "
                            f"times in a row and each time got the same result."
                        )
                    elif count >= LADDOOM_BLOCK_AT:
                        action = "block"
                        result = (
                            f"ERROR: you have called {call.name} with these exact "
                            f"arguments {count} times in a row and each time got "
                            f"the same result. The harness is blocking the repeat. "
                            f"Do something different: use the results you already "
                            f"have, or take a different action. If the task is "
                            f"done, answer the user."
                        )
                    else:
                        # Below the block threshold (observe@2 on the 2nd
                        # repeat): warn the page, but the call still runs.
                        action = "observe"
                        result = self.toolbox.call(call.name, call.arguments)

                    self._emit("tool_skipped", step=step, name=call.name)
                    self._emit("loop_warning", step=step, name=call.name,
                               count=count, action=action)
                    log(f"doom-loop: chat={self.log_tag} tool={call.name} "
                        f"x{count} action={action} step={step}")
                    if action == "stop":
                        # Every tool call in the reply needs a result or the
                        # next request is not a transcript any model server
                        # accepts, so the calls this reply had not reached yet
                        # get a placeholder and the turn ends after this step.
                        for rest in reply.tool_calls[index + 1:]:
                            self.messages.append(
                                {"role": "tool", "tool_call_id": rest.id,
                                 "content": "SKIPPED: the turn ended (doom loop).",
                                 "name": rest.name}
                            )
                        self.messages.append(
                            {"role": "tool", "tool_call_id": call.id,
                             "content": result, "name": call.name}
                        )
                        return self._stopped(step, "doom_loop")

                self.messages.append(
                    # `name` is display-only: the page draws the tool result as
                    # "NAME · result" live and after a reload. `_wire_messages`
                    # strips it, so the provider never sees it.
                    {"role": "tool", "tool_call_id": call.id, "content": result,
                     "name": call.name}
                )
                self._emit("tool_result", step=step, name=call.name, result=result)

        # 4. Ran out of budget. A harness that cannot stop is a bug, so this is
        #    a normal outcome, not an exception.
        return self._stopped(self.max_steps, "max_steps")

    def _stopped(self, steps: int, reason: str = "cancelled") -> AgentResult:
        """End the turn where it stands, keeping what it produced."""
        self._emit("stop", reason=reason, steps=steps)
        return AgentResult("", self.messages, steps, reason)
