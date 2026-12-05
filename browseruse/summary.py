"""What both browsing engines are allowed to put in the main transcript.

A page dump is thousands of characters of menus and cookie banners. The whole
point of the browsing sub-agent is that only a short answer comes back, so the
cap and the footer that says what the browse cost are shared here — not
duplicated per engine, and not left to each engine to remember.
"""

from __future__ import annotations

# The main toolbox truncates a tool result at 4,000 characters. The summary is
# capped below that on purpose, so the context line at the very bottom — the
# one that shows what this sub-agent cost — is never the part that gets cut.
MAX_SUMMARY_CHARS = 3200

NO_SUMMARY = "the browser agent finished without a written summary"


def compose_summary(footer: str, summary: str, context: str = "") -> str:
    """Return the complete tool result: footer, capped answer, cost line.

    `footer` is the one-sentence outcome ("finished after 3 steps, 2 pages"),
    `context` the discarded-context report, already prefixed with newlines or
    empty. An empty answer still gets a plain sentence, because an empty tool
    result reads like a broken tool.
    """
    text = str(summary or "").strip() or NO_SUMMARY
    if len(text) > MAX_SUMMARY_CHARS:
        text = text[:MAX_SUMMARY_CHARS] + " … [summary truncated]"
    tail = context if context.startswith("\n") else f"\n\n{context}" if context else ""
    return f"{footer}.\n\n{text}{tail}"
