"""Suggestion tags: the model's way of offering clickable next steps.

The model ends a reply with a block like::

    <<<suggestions>>>
    [{"label": "Restart server", "message": "Restart the server now."}]
    <<<end suggestions>>>

This module takes that block OUT of the reply and returns the clean text plus
the parsed actions. The tag is scaffolding: it must never reach the stored
transcript, the next turn's context, or the user's screen — only the buttons
above the composer are what the user sees. Stripping is unconditional (a
malformed block is removed even when no actions can be parsed from it), so
half-written markup can never leak into an answer.

The markers are deliberately awkward (`<<<...>>>`): plain words in braces
would collide with ordinary prose and JSON examples, and a model that echoes
a snippet of this module's docstring must not accidentally open a block.
"""

from __future__ import annotations

import json
import re

OPEN = "<<<suggestions>>>"
CLOSE = "<<<end suggestions>>>"

# A complete block: open marker, anything (including newlines), close marker.
_BLOCK = re.compile(re.escape(OPEN) + r"(.*?)" + re.escape(CLOSE), re.DOTALL)

# How many actions a turn may offer; more is noise, and the page shows them in
# one row.
MAX_ACTIONS = 3


def extract_suggestions(text: str | None) -> tuple[str | None, list[dict]]:
    """Split a reply into (clean text, actions).

    Clean text is the reply with every suggestion block removed — complete
    blocks and, for an unterminated one (a stream that ended mid-block), from
    the open marker to the end. Actions are the valid `{label, message}`
    entries of the first block that parses, at most `MAX_ACTIONS`; an
    unparseable block yields no actions but is still stripped.

    Text without an open marker comes back unchanged — same object, no
    re-encoding, no whitespace fiddling.
    """
    if not text or OPEN not in text:
        return text, []

    actions: list[dict] = []
    for match in _BLOCK.finditer(text):
        try:
            entries = json.loads(match.group(1))
        except ValueError:
            continue
        if isinstance(entries, dict):
            entries = [entries]
        if not isinstance(entries, list):
            continue
        for item in entries:
            if not isinstance(item, dict):
                continue
            label = item.get("label")
            message = item.get("message")
            if not isinstance(label, str) or not isinstance(message, str):
                continue
            label, message = label.strip(), message.strip()
            if not label or not message:
                continue
            actions.append({"label": label, "message": message})
            if len(actions) >= MAX_ACTIONS:
                break
        if len(actions) >= MAX_ACTIONS:
            break

    clean = _BLOCK.sub("", text)
    # An unterminated block (open marker, no close): everything from the
    # marker on is scaffolding too, even though no actions came of it.
    clean = re.sub(re.escape(OPEN) + r".*$", "", clean, flags=re.DOTALL)
    # The block usually sat on its own lines; do not leave a double gap.
    clean = re.sub(r"\n{3,}", "\n\n", clean).rstrip()
    return clean, actions