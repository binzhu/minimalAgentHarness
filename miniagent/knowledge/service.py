"""Per-chat knowledge service: scheduled extraction, tools, read-side injection.

The store is per user and global; this object binds it to one chat's identity
(provenance only), a history reader, and a per-chat checkpoint. Every
model-backed method is best-effort: callers log failures and never let memory
break a turn.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import Any, Callable

from ..config import KnowledgeSettings
from ..log import log
from .checkpoint import CheckpointStore
from .embed import EmbeddingClient
from .extract import extract, render_messages
from .history import batches, messages_after
from .prompt import (
    build_injection, hybrid_rank, keyword_scores, rank, tag_hot_lines,
)
from .scopes import normalize_group, resolve_group
from .store import KINDS, KnowledgeStore
from .vectors import VectorStore

_SUMMARY_FILE = re.compile(r"^(\d{4})\.md$")

_FLUSH_LOCKS: dict[str, threading.Lock] = {}
_FLUSH_GUARD = threading.Lock()


def _flush_lock(root: Path, chat_id: str) -> threading.Lock:
    key = f"{root.resolve()}::{chat_id}"
    with _FLUSH_GUARD:
        return _FLUSH_LOCKS.setdefault(key, threading.Lock())


class KnowledgeService:
    def __init__(self, store: KnowledgeStore, provider: Any, chat_id: str,
                 agent: Any | None = None, *,
                 settings: KnowledgeSettings | None = None,
                 history: Callable[[], list[dict]] | None = None,
                 checkpoints: CheckpointStore | None = None,
                 activity: Any | None = None,
                 group_stores: dict[str, KnowledgeStore] | None = None) -> None:
        self.store = store
        self.group_stores: dict[str, KnowledgeStore] = dict(group_stores or {})
        self.provider = provider
        self.chat_id = str(chat_id)
        self.agent = agent
        self.activity = activity
        self.settings = settings or KnowledgeSettings()
        self.history = history
        self.checkpoints = checkpoints or CheckpointStore(store.root)
        self._flush_lock = _flush_lock(store.root, self.chat_id)
        embed = getattr(self.settings, "embed", None)
        self.embedder: EmbeddingClient | None = None
        if (embed is not None and getattr(embed, "enabled", False)
                and getattr(embed, "base_url", None)
                and getattr(embed, "model", None)):
            self.embedder = EmbeddingClient(
                embed.base_url, embed.model,
                api_key=getattr(embed, "api_key", None))
        self.vectors = VectorStore(store.root) if self.embedder is not None else None
        self.group_vectors: dict[str, VectorStore] = (
            {name: VectorStore(group_store.root)
             for name, group_store in self.group_stores.items()}
            if self.embedder is not None else {})

    @property
    def idle_seconds(self) -> float:
        return max(0, int(self.settings.idle_minutes)) * 60.0

    # -- scheduled extraction ---------------------------------------------- #

    def extract_chat(self, source: str = "idle", *,
                     max_batches: int | None = None) -> dict:
        """Process this chat from its last successful checkpoint to the end.

        Batches are oldest-first. The checkpoint advances after every completed
        batch, even when the model returns no entries. A provider failure stops
        the pass and leaves the checkpoint at the last successful batch, so the
        next idle/startup/daily run retries it.
        """
        stats: dict[str, Any] = {
            "status": "ok", "messages": 0, "batches": 0, "written": 0,
            "failed": 0, "chat_id": self.chat_id, "source": source,
        }
        if (self.provider is None or self.history is None):
            stats["status"] = "disabled"
            return stats
        if not self._flush_lock.acquire(blocking=False):
            stats["status"] = "busy"
            return stats
        try:
            messages = self.history()
            pending = messages_after(messages, self.checkpoints.get(self.chat_id))
            stats["messages"] = len(pending)
            if not pending:
                stats["status"] = "empty"
                return stats
            chunks = batches(pending)
            log(f"knowledge: {self.chat_id} {source} processing "
                f"{len(pending)} message(s) in {len(chunks)} batch(es)")
            for index, batch in enumerate(chunks, 1):
                if max_batches is not None and stats["batches"] >= max_batches:
                    stats["status"] = "partial"
                    break
                if (self.activity is not None
                        and not self.activity.is_quiet()):
                    stats["status"] = "deferred"
                    break
                text = render_messages(batch)
                candidates: list[dict] = []
                if text:
                    try:
                        candidates = extract(
                            self.provider, text, max_entries=5,
                            label="Conversation stretch (newest last)",
                            groups=self._group_labels())
                    except Exception as exc:  # noqa: BLE001 - best effort
                        stats["status"] = "failed"
                        stats["failed"] += 1
                        log(f"knowledge: {self.chat_id} {source} batch "
                            f"{index}/{len(chunks)} failed: "
                            f"{type(exc).__name__}: {exc}")
                        break
                applied = self._apply(
                    candidates, source=source, chat_id=self.chat_id,
                    from_seg=None, to_seg=None, max_entries=5)
                try:
                    self.checkpoints.set(self.chat_id, batch[-1])
                except Exception as exc:  # noqa: BLE001 - retry is safe
                    stats["status"] = "failed"
                    stats["failed"] += 1
                    log(f"knowledge: {self.chat_id} could not save checkpoint: "
                        f"{type(exc).__name__}: {exc}")
                    break
                stats["batches"] += 1
                stats["written"] += len(applied)
            if stats["status"] == "ok":
                log(f"knowledge: {self.chat_id} {source} done: "
                    f"{stats['batches']} batch(es), {stats['written']} entries")
            return stats
        except Exception as exc:  # noqa: BLE001 - never break the caller
            stats["status"] = "failed"
            stats["failed"] += 1
            log(f"knowledge: {self.chat_id} {source} failed: "
                f"{type(exc).__name__}: {exc}")
            return stats
        finally:
            self._flush_lock.release()

    def _apply(self, candidates: list[dict], *, source: str, chat_id: str,
               from_seg: int | None, to_seg: int | None,
               max_entries: int) -> list[dict]:
        applied: list[dict] = []
        for candidate in candidates[:max_entries]:
            group = normalize_group(candidate.get("group"))
            target_store = self.store
            group_value: str | None = None
            if group is not None:
                key = self._group_key(group)
                if key is not None:
                    target_store = self.group_stores[key]
                    group_value = key
                else:
                    log(f"knowledge: unknown group {group!r} in candidate; "
                        "saved to personal memory")
            try:
                entry, action = target_store.write(
                    candidate.get("kind", "fact"),
                    candidate.get("text", ""),
                    topic=candidate.get("topic", "general"),
                    key=candidate.get("key"),
                    value=candidate.get("value"),
                    unit=candidate.get("unit"),
                    as_of=candidate.get("as_of"),
                    chat_id=chat_id,
                    from_seg=from_seg,
                    to_seg=to_seg,
                    source=source,
                    explicit=bool(candidate.get("explicit", False)),
                    group=group_value,
                )
            except Exception as exc:  # noqa: BLE001 - never fail the caller
                log(f"knowledge: skipped candidate ({type(exc).__name__}: {exc})")
                continue
            applied.append({"entry": entry, "action": action})
        if applied:
            self._refresh_vectors()
            log(f"knowledge: {chat_id} {source} wrote "
                f"{len(applied)} entr{'y' if len(applied) == 1 else 'ies'}: "
                + ", ".join(item["entry"]["id"] for item in applied))
        return applied

    def _refresh_vectors(self) -> None:
        """Embed any active entry that has no current vector (best effort)."""
        if self.embedder is None or self.vectors is None:
            return
        if self.activity is not None and not self.activity.is_quiet():
            return
        try:
            self.vectors.ensure(self.store.entries(), self.embedder)
            for name, group_store in sorted(self.group_stores.items()):
                vectors = self.group_vectors.get(name)
                if vectors is not None:
                    vectors.ensure(group_store.entries(), self.embedder)
        except Exception as exc:  # noqa: BLE001 - keyword fallback handles it
            log(f"knowledge: vector refresh failed "
                f"({type(exc).__name__}: {exc})")

    def _view_entries(self) -> list[dict]:
        """Active personal and group entries, with unique view ids."""
        entries: list[dict] = []
        for entry in self.store.entries():
            item = dict(entry)
            item["group"] = None
            item["_raw_id"] = entry.get("id")
            entries.append(item)
        for name, group_store in sorted(self.group_stores.items()):
            for entry in group_store.entries():
                item = dict(entry)
                item["group"] = name
                item["_raw_id"] = entry.get("id")
                item["id"] = f"{name}/{entry.get('id')}"
                entries.append(item)
        return entries

    def _similarities_for_views(self, query: str) -> dict[str, float]:
        """Cosine scores keyed by view id (personal ids and group/ids)."""
        if self.embedder is None or not query:
            return {}
        scores: dict[str, float] = {}
        try:
            if self.vectors is not None:
                scores.update(self.vectors.similarities(
                    self.store.entries(), query, self.embedder))
            for name, group_store in sorted(self.group_stores.items()):
                vectors = self.group_vectors.get(name)
                if vectors is None:
                    continue
                local = vectors.similarities(
                    group_store.entries(), query, self.embedder)
                scores.update({f"{name}/{entry_id}": score
                               for entry_id, score in local.items()})
        except Exception as exc:  # noqa: BLE001 - keyword fallback handles it
            log(f"knowledge: similarity lookup failed "
                f"({type(exc).__name__}: {exc})")
        return scores

    def _group_labels(self) -> tuple[str, ...]:
        """Display labels for the groups in this service's stores."""
        by_key = {item.key: item for item in self.settings.groups}
        return tuple(
            (by_key[key].label if key in by_key else key)
            for key in sorted(self.group_stores))

    def _group_key(self, value: object) -> str | None:
        """Store key for a group key or display name, or None when unknown."""
        wanted = normalize_group(value)
        if wanted is None:
            return None
        if wanted in self.group_stores:
            return wanted
        match = resolve_group(wanted, self.settings.groups)
        if match is not None and match.key in self.group_stores:
            return match.key
        return None

    def _resolve_store(self, group: str | None) -> tuple[KnowledgeStore, str | None]:
        if normalize_group(group) is None:
            return self.store, None
        key = self._group_key(group)
        if key is None:
            available = ", ".join(self._group_labels()) or "none"
            raise ValueError(
                f"group {group!r} is not available; available groups: "
                f"{available}")
        return self.group_stores[key], key

    # -- tool methods -------------------------------------------------------- #

    def write_command(self, kind: str, topic: str, text: str, *,
                      key: str | None = None, value: Any = None,
                      unit: str | None = None,
                      as_of: str | None = None,
                      group: str | None = None) -> str:
        target_store, group_value = self._resolve_store(group)
        entry, action = target_store.write(
            kind, text, topic=topic or "general", key=key, value=value,
            unit=unit, as_of=as_of, chat_id=self.chat_id,
            from_seg=None, to_seg=None, source="tool", explicit=True,
            group=group_value,
        )
        self._refresh_vectors()
        scope = f" / shared: {group_value}" if group_value else ""
        return (f"{action}: [{entry['id']}] ({entry['kind']} / {entry['topic']}"
                f"{scope}) {entry['text']}")

    def search_command(self, query: str, *, topic: str | None = None,
                       kind: str | None = None, limit: int = 10) -> str:
        text = str(query or "").strip()
        if not text:
            raise ValueError("query is empty")
        if kind is not None:
            kind = str(kind).strip().lower()
            if kind and kind not in KINDS:
                raise ValueError(f"kind must be one of {', '.join(KINDS)}")
        try:
            wanted = int(limit)
        except (TypeError, ValueError):
            raise ValueError(f"limit must be a number, got {limit!r}") from None
        wanted = max(1, min(wanted, 20))
        topic_value = str(topic).strip().lower() if topic else None
        candidates = [
            entry for entry in self._view_entries()
            if (topic_value is None
                or str(entry.get("topic", "")).lower() == topic_value)
            and (kind is None or entry.get("kind") == kind)
        ]
        if self.embedder is not None:
            entries = hybrid_rank(candidates, text,
                                  self._similarities_for_views(text),
                                  limit=wanted)
        else:
            scores = keyword_scores(candidates, text)
            scored = [(scores[entry_id], entry) for entry in candidates
                      if (entry_id := str(entry.get("id") or "")) in scores]
            scored.sort(key=lambda pair: (
                pair[0], pair[1].get("updated") or "",
                pair[1].get("id") or ""), reverse=True)
            entries = [entry for _, entry in scored[:wanted]]
        if not entries:
            return "No matching knowledge entries."
        personal_ids: list[str] = []
        group_ids: dict[str, list[str]] = {}
        for entry in entries:
            group = entry.get("group")
            raw_id = str(entry.get("_raw_id") or entry.get("id") or "")
            if group and group in self.group_stores:
                group_ids.setdefault(group, []).append(raw_id)
            else:
                personal_ids.append(raw_id)
        self.store.record_use(personal_ids)
        for group, ids in group_ids.items():
            self.group_stores[group].record_use(ids)
        lines: list[str] = []
        for entry in entries:
            meta: list[str] = [str(entry.get("kind") or "fact"),
                               str(entry.get("topic") or "general")]
            if entry.get("group"):
                meta.append(f"shared: {entry['group']}")
            if entry.get("as_of"):
                meta.append(f"as of {entry['as_of']}")
            parts = [f"- [{entry['id']}] ({' / '.join(meta)}) {entry.get('text')}"]
            extra: list[str] = []
            if entry.get("value") not in (None, ""):
                value = str(entry.get("value"))
                if entry.get("unit"):
                    value += f" {entry['unit']}"
                extra.append(f"value={value}")
            if entry.get("group"):
                extra.append(f"group={entry['group']}")
            if entry.get("chat_id"):
                extra.append(f"chat={entry['chat_id']}")
            if entry.get("from_seg") is not None:
                extra.append(f"seg={entry['from_seg']}")
            if entry.get("source"):
                extra.append(f"source={entry['source']}")
            if extra:
                parts.append("  " + "; ".join(extra))
            lines.append("\n".join(parts))
        return "\n".join(lines)

    # -- read-side injection ------------------------------------------------ #

    def injection(self) -> str | None:
        """The memory block for this request, or None when there is nothing.

        Includes the user's personal store plus every shared group store they
        belong to; group entries carry a group label and namespaced id.
        """
        try:
            hot = list(self.store.hot_lines())
            for name, group_store in sorted(self.group_stores.items()):
                hot.extend(tag_hot_lines(group_store.hot_lines(), name))
            entries = self._view_entries()
            query = self._query()
            if self.embedder is not None:
                relevant = hybrid_rank(
                    entries, query,
                    self._similarities_for_views(query), limit=4)
            else:
                relevant = rank(entries, query, limit=4) if query else []
            return build_injection(hot, relevant)
        except Exception as exc:  # noqa: BLE001 - fall back to no memory
            log(f"knowledge: injection failed ({type(exc).__name__}: {exc})")
            return None

    def _query(self) -> str:
        if self.agent is None:
            return ""
        parts: list[str] = []
        messages = getattr(self.agent, "messages", None) or []
        for message in reversed(messages):
            if not isinstance(message, dict) or message.get("failed"):
                continue
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if isinstance(content, list):
                text = " ".join(str(part.get("text") or "") for part in content
                                if isinstance(part, dict)
                                and part.get("type") == "text")
            else:
                text = str(content or "")
            text = " ".join(text.split())
            if text:
                parts.append(text)
            if len(parts) >= 2:
                break
        return " ".join(reversed(parts))[:1000]


def backfill(user_dir: Path | str, user_id: str, provider: Any, *,
             max_entries: int = 5,
             settings: KnowledgeSettings | None = None) -> dict:
    """Distil every not-yet-backfilled summary file under one user's memory.

    Summaries live in `memory/summaries/` (legacy chat, chat id = user) and
    `memory/<chat>/summaries/` (newer chats). A segment with any existing
    `source="summary"` entry is skipped, so re-running is cheap and safe.
    """
    memory = Path(user_dir) / "memory"
    store = KnowledgeStore(memory / "knowledge")
    service = KnowledgeService(store, provider, user_id, settings=settings)
    seen = {
        (entry.get("chat_id"), entry.get("from_seg"))
        for entry in store.entries(active_only=False)
        if entry.get("source") == "summary"
    }
    files: list[tuple[str, int, Path]] = []
    for path in sorted(memory.glob("summaries/*.md")):
        match = _SUMMARY_FILE.match(path.name)
        if match:
            files.append((user_id, int(match.group(1)), path))
    for path in sorted(memory.glob("*/summaries/*.md")):
        chat_dir = path.parents[1]
        if chat_dir.name in {"knowledge", "email"}:
            continue
        match = _SUMMARY_FILE.match(path.name)
        if match:
            files.append((f"{user_id}/{chat_dir.name}", int(match.group(1)), path))

    stats = {"files": len(files), "skipped": 0, "written": 0, "failed": 0}
    for chat_id, seq, path in files:
        if (chat_id, seq) in seen:
            stats["skipped"] += 1
            continue
        try:
            summary = path.read_text(encoding="utf-8").strip()
            if not summary:
                stats["skipped"] += 1
                continue
            candidates = extract(provider, summary, max_entries=max_entries,
                                 label="Summary of an earlier conversation segment")
            applied = service._apply(candidates, source="summary", chat_id=chat_id,
                                     from_seg=seq, to_seg=seq,
                                     max_entries=max_entries)
            stats["written"] += len(applied)
            seen.add((chat_id, seq))
            log(f"knowledge: backfill {chat_id} seg {seq}: {len(applied)} entries")
        except Exception as exc:  # noqa: BLE001 - one bad summary must not stop
            stats["failed"] += 1
            log(f"knowledge: backfill {chat_id} seg {seq} failed: "
                f"{type(exc).__name__}: {exc}")
    return stats


__all__ = ["KnowledgeService", "backfill"]
