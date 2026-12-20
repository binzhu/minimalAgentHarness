"""Which shared knowledge groups a user belongs to.

Groups are configuration, not state: `knowledge.groups` in `config/server.json`
lists them as `{name, type, users}` objects. Each group keeps its own
`KnowledgeStore` under `groups/<key>/knowledge/`, where `key` is the safe id
derived from the arbitrary display name. Shared group documents live beside it
in `groups/<key>/documents/`. This module has no files and
no model calls; it only answers membership and lookup questions from the loaded
settings.
"""

from __future__ import annotations

from typing import Iterable

from ..config import GroupSettings


def groups_for(user_id: str,
               groups: Iterable[GroupSettings] | None) -> tuple[GroupSettings, ...]:
    """Groups `user_id` belongs to, sorted by folder key."""
    wanted = str(user_id or "").strip()
    if not wanted or not groups:
        return ()
    found = [group for group in groups if wanted in group.users]
    return tuple(sorted(found, key=lambda group: group.key))


def resolve_group(value: object,
                  groups: Iterable[GroupSettings] | None) -> GroupSettings | None:
    """Find a group by folder key, display name or `name (type)` label."""
    if value is None or not groups:
        return None
    text = " ".join(str(value).strip().lower().split())
    if not text:
        return None
    for group in groups:
        if text in (group.key, group.name.lower(), group.label.lower()):
            return group
    return None


def normalize_group(value: object) -> str | None:
    """A cleaned group name from model or tool input, or None when empty."""
    if value is None:
        return None
    text = " ".join(str(value).strip().lower().split())
    return text or None


__all__ = ["groups_for", "normalize_group", "resolve_group"]
