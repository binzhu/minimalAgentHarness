"""What a page looks like to the model: text, plus numbered things to act on.

A raw DOM is megabytes and mostly irrelevant. A screenshot is a picture of
text the model could have read. This module picks the middle ground the
sub-agent actually needs:

* the page's visible text, whitespace-collapsed and capped,
* every visible interactive element, numbered, with a stable `data-mi-id`
  attribute so the next `click`/`type` can name it without inventing CSS
  selectors.

Numbering lives in the DOM, not in this module, so it survives between calls on
the same page. A navigation replaces the document, and the ids start again —
which is exactly why every action returns a fresh snapshot.
"""

from __future__ import annotations

from typing import Any

# Pages that are really a gate rather than a destination. The sub-agent should
# see that in the snapshot and route around it, not spend a step retrying the
# same site or trying to solve the challenge. Matching is deliberately narrow:
# these phrases are rare in ordinary content, and a false positive only adds a
# warning line above the page text.
_BLOCK_PHRASES = (
    "unusual traffic",
    "verify you are human",
    "confirm this search was made by a human",
    "complete the following challenge",
    "are you a robot",
    "enable javascript and cookies to continue",
    "access denied",
    "too many requests",
)


def _blocked_note(text: str) -> str:
    """A warning line when the page looks like a bot check, else an empty string."""
    if not text or len(text) > 4000:
        return ""
    lowered = text.lower()
    for phrase in _BLOCK_PHRASES:
        if phrase in lowered:
            return (
                f"!! this looks like a bot or verification page ({phrase!r}). "
                "Do not retry it or try to solve it: use web_search or open "
                "another site directly."
            )
    return ""

# Runs in the page. Keep it self-contained: no imports, no helpers from here.
SNAPSHOT_JS = r"""
(() => {
  const MAX_ELEMENTS = 80;
  const MAX_TEXT = 20000;
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim();

  const visible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden') {
      return false;
    }
    const box = el.getBoundingClientRect();
    return box.width > 1 && box.height > 1;
  };

  document.querySelectorAll('[data-mi-id]').forEach((el) => {
    el.removeAttribute('data-mi-id');
  });

  const selector = [
    'a[href]', 'button', 'input', 'select', 'textarea', 'summary',
    '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]',
    '[role="tab"]', '[role="menuitem"]', '[contenteditable="true"]'
  ].join(',');

  const elements = [];
  for (const el of document.querySelectorAll(selector)) {
    if (elements.length >= MAX_ELEMENTS) break;
    if (!visible(el)) continue;
    const id = elements.length;
    el.setAttribute('data-mi-id', String(id));
    const label = clean(
      el.innerText || el.value || el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') || el.getAttribute('title') ||
      el.getAttribute('name') || el.textContent || ''
    ).slice(0, 120);
    const item = {id, tag: el.tagName.toLowerCase(), label};
    if (el.tagName === 'A' && el.href) item.href = String(el.href).slice(0, 200);
    if (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA') {
      item.type = el.type || 'text';
      if (el.value) item.value = clean(el.value).slice(0, 80);
    }
    if (el.tagName === 'SELECT' && el.value) item.value = clean(el.value).slice(0, 80);
    if (el.disabled) item.disabled = true;
    if (el.checked) item.checked = true;
    elements.push(item);
  }

  // Keep line structure: a page's text is a document, not a sentence, and a
  // list or a table read as one long line is much harder to use. Only runs of
  // spaces and blank lines are collapsed.
  const body = document.body ? document.body.innerText : '';
  const text = body
    .replace(/[ \t\f\v]+/g, ' ')
    .replace(/\n\s*\n\s*\n+/g, '\n\n')
    .trim();
  const root = document.documentElement;
  return {
    url: location.href,
    title: clean(document.title),
    text: text.slice(0, MAX_TEXT),
    truncated: text.length > MAX_TEXT,
    elements,
    scroll: {
      y: Math.round(window.scrollY || 0),
      height: Math.round((root && root.scrollHeight) || 0),
      view: Math.round(window.innerHeight || 0)
    }
  };
})()
"""


def format_snapshot(data: Any, max_chars: int = 6000) -> str:
    """Render the page description the model reads. Empty is still an answer."""
    if not isinstance(data, dict):
        return "the page returned no snapshot"

    lines: list[str] = []
    url = str(data.get("url") or "")
    title = str(data.get("title") or "")
    if url:
        lines.append(f"url: {url}")
    if title:
        lines.append(f"title: {title}")

    scroll = data.get("scroll") or {}
    if (isinstance(scroll, dict) and scroll.get("height")
            and scroll["height"] > scroll.get("view", 0)):
        lines.append(
            f"page: {scroll.get('y', 0)}/{scroll['height']} px scrolled, "
            f"viewport {scroll.get('view', 0)} px"
        )

    text = str(data.get("text") or "")
    note = _blocked_note(text)
    if note:
        lines.append("")
        lines.append(note)
    if text:
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n... [page text truncated at {max_chars} chars]"
        lines.append("")
        lines.append(text)
    else:
        lines.append("")
        lines.append("(no readable text on this page)")

    elements = data.get("elements") or []
    if isinstance(elements, list) and elements:
        lines.append("")
        lines.append(f"interactive elements ({len(elements)}), use the id:")
        for item in elements:
            if not isinstance(item, dict):
                continue
            bits = [f"[{item.get('id')}]", str(item.get("tag") or "?")]
            label = str(item.get("label") or "").strip()
            bits.append(f'"{label}"' if label else "(no label)")
            if item.get("type"):
                bits.append(f"type={item['type']}")
            if item.get("value"):
                bits.append(f"value={item['value']!r}")
            if item.get("href"):
                bits.append(f"-> {item['href']}")
            if item.get("disabled"):
                bits.append("(disabled)")
            if item.get("checked"):
                bits.append("(checked)")
            lines.append(" ".join(bits))
    else:
        lines.append("")
        lines.append("(no interactive elements found)")

    return "\n".join(lines).strip()
