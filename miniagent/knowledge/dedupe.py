"""No-model duplicate cleanup for knowledge stores and dated records.

The weekly cleanup pass calls this after deleting finished deleted chats. It
scans every user folder under `users/` (never `secrets` or `_`-prefixed
folders) plus the configured shared group stores under `groups/`, and removes:

* duplicate active knowledge entries (same key, or same topic with equal or
  similar text; the newest entry stays);
* exact duplicate rows in `records.db` and duplicate entity aliases.

Nothing here calls a model. A broken store is logged and the rest continue.
"""

from __future__ import annotations

from typing import Any, Iterable

from ..log import log
from ..records.store import RecordStore
from .store import KnowledgeStore


def dedupe_store(store: KnowledgeStore) -> dict[str, int]:
    """Remove duplicate active entries from one knowledge store."""
    return store.dedupe()


def dedupe_records(path: Any) -> dict[str, int]:
    """Remove duplicate rows and aliases from one records database."""
    return RecordStore(path).dedupe()


def dedupe_all(userdata: Any, groups: Iterable[Any] = ()) -> dict[str, int]:
    """Run the duplicate cleanup over every user and configured group store.

    Returns totals: `know_entries` duplicate entries removed, `records`
    duplicate record rows removed, `aliases` duplicate aliases removed, and
    `failed` stores that could not be read or written.
    """
    totals = {"know_entries": 0, "records": 0, "aliases": 0, "failed": 0}
    roots: list[tuple[str, Any, Any]] = []
    try:
        children = sorted(userdata.root.iterdir())
    except OSError:
        children = []
    for child in children:
        if not child.is_dir() or child.name.startswith("_"):
            continue
        if not (child / "memory").is_dir():
            continue
        try:
            roots.append((child.name, userdata.knowledge(child.name),
                          userdata.records(child.name)))
        except ValueError:
            continue
    for group in groups:
        try:
            root = userdata.group_knowledge(group.key)
        except (AttributeError, ValueError):
            continue
        if root.is_dir():
            roots.append((f"group {getattr(group, 'name', group)}", root, None))

    for label, knowledge_root, records_path in roots:
        if (knowledge_root / "entries.jsonl").is_file():
            try:
                stats = dedupe_store(KnowledgeStore(knowledge_root))
                if stats.get("entries"):
                    totals["know_entries"] += int(stats["entries"])
                    log(f"cleanup: {label}: removed {stats['entries']} "
                        "duplicate knowledge entr"
                        f"{'y' if stats['entries'] == 1 else 'ies'}")
            except Exception as exc:  # noqa: BLE001 - one store must not stop all
                totals["failed"] += 1
                log(f"cleanup: duplicate knowledge check failed for {label}: "
                    f"{type(exc).__name__}: {exc}")
        if records_path is not None and records_path.is_file():
            try:
                stats = dedupe_records(records_path)
                totals["records"] += int(stats.get("records", 0))
                totals["aliases"] += int(stats.get("aliases", 0))
                if stats.get("records") or stats.get("aliases"):
                    log(f"cleanup: {label}: removed {stats.get('records', 0)} "
                        f"duplicate record(s), {stats.get('aliases', 0)} "
                        "duplicate alias(es)")
            except Exception as exc:  # noqa: BLE001 - one store must not stop all
                totals["failed"] += 1
                log(f"cleanup: duplicate records check failed for {label}: "
                    f"{type(exc).__name__}: {exc}")
    return totals


__all__ = ["dedupe_all", "dedupe_records", "dedupe_store"]
