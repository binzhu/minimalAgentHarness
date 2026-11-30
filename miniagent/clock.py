"""The one line of the system prompt that changes by itself: today's date.

Why this exists at all: the model has no clock. Ask it what day it is and it
either guesses, or spends a tool call finding out — and in a server session
that outlives midnight, an answer true yesterday is worse than no answer.

Why it reads the clock instead of running `date`: that command is a thin
wrapper over the same clock this module reads, one subprocess and a few
milliseconds later, with PATH and sandbox failure modes attached. There is no
second, more accurate clock to consult.

The wording is a *prefix*, not a sentence to parse: the model is told the date,
not asked to derive it.
"""

from __future__ import annotations

from datetime import date


def today_line() -> str:
    """`Current date: 2026-11-30 (Sunday, local time).`

    ISO order, because it sorts and parses unambiguously; the weekday because
    "next Friday" and "the 3rd" are how people actually talk about dates; "local
    time" because that is the clock the tools and the user's shell share.
    """
    today = date.today()
    return f"Current date: {today.isoformat()} ({today.strftime('%A')}, local time)."
