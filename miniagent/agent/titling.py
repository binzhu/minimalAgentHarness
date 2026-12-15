"""One model call that names a chat after its first answer.

A chat starts with a random placeholder name (`fantastic bike`). Once the first
exchange has happened there is something to name it after, so the first answer
earns a short title like `venice trip budget`.

The title is made by a *separate* call, not by a tag in the answer. The answer
is the thing the person asked for; asking the same reply to also carry a name
means stripping that tag out of the stored message, the wire messages, the
archive, the compacted summary and the streamed text — five places, for a name.
A small focused call costs one request per chat, ever, and cannot damage an
answer. It also has its own prompt, so the title comes back in one predictable
shape.

This module only asks and cleans; who stores the title, and whether the person
has already named the chat themselves, is the server's business.
"""

from __future__ import annotations

from typing import Any

# The instruction is short on purpose: the model's only job here is the name,
# so a longer briefing only gives it more to argue with.
INSTRUCTION = (
    "You name conversations. Read the exchange below and answer with a title "
    "for it: 2 to 5 plain words saying what it is about. Use the language the "
    "person wrote in. Answer with the title only — no quotes, no full stop, no "
    "'Title:' prefix, no explanation."
)

# How much of the exchange the namer sees. The first user message is the
# subject; the first part of the answer says what came of it. The tail is cut
# rather than summarised, so the call stays small and cheap.
MAX_USER_CHARS = 800
MAX_ANSWER_CHARS = 800

# A title is drawn in a narrow drawer row, so it is one short line.
MAX_TITLE_CHARS = 60

# Labels a model likes to add even when told not to.
_PREFIXES = ("title:", "chat title:", "name:", "topic:", "title -", "title —")


def suggest_title(provider: Any, user_text: str, answer_text: str) -> str | None:
    """Ask the model for a title. Returns `None` when there is nothing usable.

    Never raises: a failed naming call is a chat that keeps its placeholder
    name, not a failed turn. The caller runs this off the turn's thread, so a
    slow model delays nothing.
    """
    briefing = render(user_text, answer_text)
    if not briefing:
        return None
    try:
        reply = provider.complete(
            [
                {"role": "system", "content": INSTRUCTION},
                {"role": "user", "content": briefing},
            ],
            [],
        )
    except Exception:  # noqa: BLE001 - naming is best effort
        return None
    # A thinking model may leave `content` empty and put the words in its
    # reasoning channel; take whichever has text.
    return clean_title(getattr(reply, "content", None)
                       or getattr(reply, "reasoning", None))


def render(user_text: str, answer_text: str) -> str:
    """The briefing the namer reads: the exchange, cut to a small size."""
    person = _cut(" ".join((user_text or "").split()), MAX_USER_CHARS)
    answer = _cut(" ".join((answer_text or "").split()), MAX_ANSWER_CHARS)
    if not person:
        return ""
    parts = [f"Person: {person}"]
    if answer:
        parts.append(f"Answer: {answer}")
    return "\n\n".join(parts)


def clean_title(text: str | None) -> str | None:
    """The model's reply as a title, or `None` if nothing is left.

    Models answer shapes like `"Venice trip"`, `Title: Venice trip.` and
    `**venice trip**` even with instructions against them. This keeps the
    words and drops the wrapping.
    """
    # A whole reply of several lines is not a title: take the first line, which
    # is where a model puts the answer before explaining itself.
    lines = [line for line in (text or "").splitlines() if line.strip()]
    if not lines:
        return None
    title = " ".join(lines[0].split())
    lowered = title.lower()
    for prefix in _PREFIXES:
        if lowered.startswith(prefix):
            title = title[len(prefix):].strip()
            break
    title = title.strip(" \t\"'`*_")
    title = title.rstrip(" .!?:;,")
    title = " ".join(title.split())
    if not title:
        return None
    return _cut(title, MAX_TITLE_CHARS)


def _cut(text: str, limit: int) -> str:
    """Cut at a word boundary, so a title or a briefing never ends mid-word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    space = cut.rfind(" ")
    return (cut[:space] if space > limit // 2 else cut).rstrip()
