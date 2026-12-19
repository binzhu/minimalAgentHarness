"""Render durable notes for the request's trailing live-context message.

The injection is deliberately small and plain: the always-on hot bullets from
`hot.md`, then a few keyword-matched active entries for the current user text.
Everything is character-capped; `None` means "add nothing", so a missing or
broken store leaves the base live context untouched. No model calls here.
"""

from __future__ import annotations

import re

HEADER = ("[memory — durable notes about the user, kept across chats; use them "
          "when relevant, do not recite them unless asked]")
MAX_INJECT_CHARS = 2048
# Semantic matches below this cosine score are noise, not a hint.
# Tuned for embeddinggemma on short notes: related pairs score ~0.38-0.60,
# unrelated text ~0.30-0.35.
SEMANTIC_MIN = 0.40
# How much a cosine point is worth against one keyword match.
SEMANTIC_WEIGHT = 2.0

_TOKEN = re.compile(r"[a-z0-9]+")
_ID_IN_LINE = re.compile(r"\[((?:[a-z0-9_-]+/)?k-\d+)\]")


def tokens(text: str) -> set[str]:
    return {token for token in _TOKEN.findall(str(text or "").lower())
            if len(token) >= 2 or token.isdigit()}


def keyword_scores(entries: list[dict], query: str | None) -> dict[str, float]:
    """Keyword score per active entry id; no entry when no word overlaps."""
    terms = tokens(query or "")
    if not terms:
        return {}
    scores: dict[str, float] = {}
    for entry in entries:
        if not entry.get("active", True):
            continue
        text_tokens = tokens(entry.get("text") or "")
        meta_tokens = tokens(" ".join(str(entry.get(key) or "")
                                      for key in ("topic", "key", "value")))
        haystack = text_tokens | meta_tokens
        if not (terms & haystack):
            continue
        score = 0.0
        for term in terms:
            if term in text_tokens:
                score += 1.0
            elif term in meta_tokens:
                score += 2.0
        entry_id = str(entry.get("id") or "")
        if entry_id:
            scores[entry_id] = score
    return scores


def rank(entries: list[dict], query: str | None, limit: int = 4) -> list[dict]:
    """Best keyword matches for a query, active entries only (caller filters)."""
    if limit <= 0:
        return []
    scores = keyword_scores(entries, query)
    if not scores:
        return []
    scored = [(scores[entry_id], entry) for entry in entries
              if entry.get("active", True)
              and (entry_id := str(entry.get("id") or "")) in scores]
    scored.sort(key=lambda pair: (pair[0], pair[1].get("updated") or "",
                                  pair[1].get("id") or ""), reverse=True)
    return [entry for _, entry in scored[:limit]]


def hybrid_rank(entries: list[dict], query: str | None,
                similarities: dict[str, float] | None = None,
                limit: int = 4, *,
                min_similarity: float = SEMANTIC_MIN,
                weight: float = SEMANTIC_WEIGHT) -> list[dict]:
    """Keyword plus meaning: an entry can match by words or by closeness.

    A semantic-only match needs `min_similarity` so weak neighbours do not
    fill the slots. Without `similarities` this is exactly `rank`.
    """
    if limit <= 0:
        return []
    keyword = keyword_scores(entries, query)
    semantic = similarities or {}
    scored: list[tuple[float, dict]] = []
    for entry in entries:
        if not entry.get("active", True):
            continue
        entry_id = str(entry.get("id") or "")
        words = keyword.get(entry_id, 0.0)
        closeness = float(semantic.get(entry_id, 0.0) or 0.0)
        if not words and closeness < min_similarity:
            continue
        score = words + (weight * closeness if closeness > 0 else 0.0)
        scored.append((score, entry))
    scored.sort(key=lambda pair: (pair[0], pair[1].get("updated") or "",
                                  pair[1].get("id") or ""), reverse=True)
    return [entry for _, entry in scored[:limit]]


def tag_hot_lines(lines: list[str], group: str) -> list[str]:
    """Prefix generated entry ids in hot lines with their group name."""
    return [re.sub(r"\[(k-\d+)\]", rf"[{group}/\1]", str(line))
            for line in lines]


def bullet(entry: dict, max_text: int = 240) -> str:
    text = " ".join(str(entry.get("text") or "").split())
    if len(text) > max_text:
        text = text[: max_text - 1].rstrip() + "…"
    meta = [str(entry.get("kind") or "fact"), str(entry.get("topic") or "general")]
    if entry.get("group"):
        meta.append(f"shared: {entry['group']}")
    if entry.get("as_of"):
        meta.append(f"as of {entry['as_of']}")
    return f"- [{entry.get('id')}] ({' / '.join(meta)}) {text}"


def build_injection(hot_lines: list[str], relevant: list[dict], *,
                    max_chars: int = MAX_INJECT_CHARS) -> str | None:
    """Compose the memory block, or None when there is nothing to say."""
    hot_lines = [line.strip() for line in hot_lines if str(line).strip()]
    relevant = [entry for entry in relevant if isinstance(entry, dict)]
    if not hot_lines and not relevant:
        return None

    lines: list[str] = [HEADER]
    used = len(HEADER) + 1
    seen_ids: set[str] = set()
    if hot_lines:
        marker = "Always-on notes:"
        if used + len(marker) + 1 > max_chars:
            return None
        lines.append(marker)
        used += len(marker) + 1
        for line in hot_lines:
            seen_ids.update(_ID_IN_LINE.findall(line))
            cost = len(line) + 1
            if used + cost > max_chars:
                break
            lines.append(line)
            used += cost
    fresh = [entry for entry in relevant
             if str(entry.get("id") or "") not in seen_ids]
    if fresh:
        header = "Relevant to this conversation:"
        block = [header]
        block_used = len(header) + 1
        for entry in fresh:
            line = bullet(entry)
            if used + block_used + len(line) + 1 > max_chars:
                continue
            block.append(line)
            block_used += len(line) + 1
        if len(block) > 1:
            lines.extend(block)
    if len(lines) == 1:
        return None
    return "\n".join(lines)


def compose_live(base: str | None, injection: str | None) -> str | None:
    """Keep the existing live context and append the memory block after it."""
    base = (base or "").strip()
    injection = (injection or "").strip()
    if base and injection:
        return base + "\n\n" + injection
    return base or injection or None


__all__ = ["HEADER", "MAX_INJECT_CHARS", "SEMANTIC_MIN", "SEMANTIC_WEIGHT",
           "build_injection", "bullet", "compose_live", "hybrid_rank",
           "keyword_scores", "rank", "tag_hot_lines", "tokens"]
