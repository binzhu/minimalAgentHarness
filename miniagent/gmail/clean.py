"""Cleaning email bodies before the model sees them.

Incoming mail carries more than the message: HTML tags, old quoted replies,
signatures and legal footers. Feeding all of that to a triage model costs
tokens and blurs the point. These are plain text functions with no dependencies
so each rule can be tested on its own.
"""

from __future__ import annotations

import html as _html
import re

__all__ = ["MAX_CHARS", "html_to_text", "strip_quoted", "strip_signature",
           "clean_text"]

# Enough for any real email, small enough to keep one triage call cheap.
MAX_CHARS = 12000

_BLOCK_TAGS = re.compile(
    r"</?(?:p|div|br|tr|li|ul|ol|table|h[1-6]|section|article|blockquote|hr)\b[^>]*>",
    re.IGNORECASE,
)
_SCRIPT_STYLE = re.compile(
    r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL
)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG = re.compile(r"<[^>]+>")

_QUOTE_HEADER = re.compile(
    r"^(?:-{2,}\s*original message\s*-{2,}|_{5,}|"
    r"on .+wrote:\s*|on .+\n.+wrote:\s*)$",
    re.IGNORECASE,
)
_SIGNATURE = re.compile(
    r"^(?:--\s*$|sent from my \w+|get outlook for \w+|"
    r"this (?:email|message) was sent from .+)$",
    re.IGNORECASE,
)
_OUTLOOK_BLOCK = re.compile(
    r"^\s*(?:from|sent|to|subject):\s", re.IGNORECASE
)


def html_to_text(raw: str) -> str:
    """Turn HTML into readable plain text, keeping paragraph breaks."""
    text = _SCRIPT_STYLE.sub(" ", raw)
    text = _COMMENT.sub(" ", text)
    text = _BLOCK_TAGS.sub("\n", text)
    text = _TAG.sub("", text)
    text = _html.unescape(text)
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(lines)


def strip_quoted(text: str) -> str:
    """Drop quoted reply blocks and the old-message header above them."""
    lines = text.splitlines()
    kept: list[str] = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if _QUOTE_HEADER.match(stripped):
            break
        if stripped.startswith(">"):
            continue
        # Outlook's "From: ... / Sent: ... / To: ..." header block only cuts
        # when it starts after some content and looks like a header block, not
        # a word "From:" in a sentence.
        if (kept and _OUTLOOK_BLOCK.match(line)
                and index + 1 < len(lines)
                and re.match(r"^\s*(?:sent|date):", lines[index + 1], re.IGNORECASE)):
            break
        kept.append(line)
    return "\n".join(kept)


def strip_signature(text: str) -> str:
    """Drop the signature block at the end, when one is clearly marked."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if _SIGNATURE.match(line.strip()):
            return "\n".join(lines[:index])
    return text


def clean_text(text: str, *, is_html: bool = False,
               max_chars: int = MAX_CHARS) -> str:
    """HTML -> text, quotes and signatures gone, whitespace normalised, capped."""
    value = html_to_text(text) if is_html else text
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    value = strip_quoted(value)
    value = strip_signature(value)
    lines = [line.rstrip() for line in value.splitlines()]
    out: list[str] = []
    blank = 0
    for line in lines:
        if line.strip():
            blank = 0
            out.append(line)
        else:
            blank += 1
            if blank <= 1:
                out.append("")
    result = "\n".join(out).strip()
    if max_chars > 0 and len(result) > max_chars:
        result = result[:max_chars].rstrip() + "\n[... cut ...]"
    return result
