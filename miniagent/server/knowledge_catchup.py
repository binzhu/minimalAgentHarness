"""Startup, daily and cleanup passes for scheduled knowledge extraction.

This is not a cron chat job: it produces no message and needs no chat turn. It
walks live chats and deleted chats not yet extracted, skips any busy chat, and
lets each chat's KnowledgeService process messages after its last successful
checkpoint. The first pass for a chat has no checkpoint, so it processes the
whole history once. When a deleted chat's pass finishes, the chat is marked
extracted; a weekly no-model pass then removes the files of deleted, extracted
chats.

Idle extraction lives in Session; this worker covers chats that never go idle
and messages from a previous process that stopped before its idle timer fired.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ..agent.scope import apply_user_scope
from ..agent.worklog import write_worklog
from ..config import WEEKDAYS, KnowledgeSettings
from ..knowledge.checkpoint import CheckpointStore
from ..knowledge.dedupe import dedupe_all
from ..knowledge.history import message_time
from ..knowledge.scopes import groups_for
from ..knowledge.service import KnowledgeService
from ..knowledge.store import KnowledgeStore
from ..knowledge.verify import verify_store
from ..knowledge.verify_agent import AGENT_NAME, build_verify_toolbox
from ..log import log
from .chat_cleanup import cleanup_deleted_chats
from .chats import owner_of
from .knowledge_history import read_chat_history


class KnowledgeCatchup:
    """One background thread: startup pass, then a daily safety net."""

    def __init__(self, *,
                 userdata: Any,
                 chats_index: Any,
                 chats: Any,
                 provider_factory: Callable[[], Any],
                 settings: KnowledgeSettings,
                 state_path: Path | str,
                 poll_seconds: float = 30.0,
                 activity: Any | None = None,
                 workspace: str | Path | None = None,
                 tool_settings: Any | None = None,
                 is_admin: Callable[[str], bool] | None = None) -> None:
        self.userdata = userdata
        self.chats_index = chats_index
        self.chats = chats
        self.provider_factory = provider_factory
        self.settings = settings
        self.activity = activity
        self.workspace = workspace
        self.tool_settings = tool_settings
        # Admin check for the verify tools. None keeps the old unrestricted
        # behavior, used only by tests that build the worker on their own.
        self.is_admin = is_admin
        self._deferred: set[str] = set()
        self._verify_toolboxes: dict[str, Any] = {}
        self._verify_noted: set[str] = set()
        self.state_path = Path(state_path)
        self.poll_seconds = max(1.0, float(poll_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._provider: Any | None = None
        self._provider_lock = threading.Lock()
        self._state_lock = threading.Lock()

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="knowledge-catchup", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)

    # -- scheduling --------------------------------------------------------- #

    def _run(self) -> None:
        try:
            startup_pending = bool(self.settings.startup_catchup)
            while not self._stop.is_set():
                if startup_pending and self._catch_up("startup"):
                    startup_pending = False
                if self._daily_due() and self._catch_up("daily"):
                    self._mark_daily()
                if self._verify_due() and self._verify():
                    self._mark_verify()
                if self._cleanup_due() and self._cleanup():
                    self._mark_cleanup()
                self._stop.wait(self.poll_seconds)
        except Exception as exc:  # noqa: BLE001 - the worker must not kill the server
            log(f"knowledge: catch-up worker stopped: "
                f"{type(exc).__name__}: {exc}")

    def _quiet(self) -> bool:
        return self.activity is None or self.activity.is_quiet()

    def _catch_up(self, source: str) -> bool:
        if not self._quiet():
            if source not in self._deferred:
                self._deferred.add(source)
                log(f"knowledge: {source} catch-up delayed "
                    f"(recent chat turn)")
            return False
        self._deferred.discard(source)
        entries = self._extraction_entries()
        if not entries:
            return True
        log(f"knowledge: {source} catch-up over {len(entries)} chat(s)")
        daily: dict[str, dict[str, int]] = {}
        for entry in entries:
            if self._stop.is_set():
                return False
            if not self._quiet():
                return False
            chat_id = str(entry.get("id") or "")
            if not chat_id:
                continue
            owner = owner_of(chat_id)
            if source == "daily":
                daily.setdefault(owner, {
                    "chats": 0, "chat_messages": 0, "batches": 0,
                    "written": 0, "failed": 0, "skipped": 0,
                })["chats"] += 1
            if self._busy(chat_id):
                if source == "daily":
                    daily[owner]["skipped"] += 1
                log(f"knowledge: {chat_id} {source} skipped (chat is busy)")
                continue
            try:
                stats = self._service(chat_id).extract_chat(source=source)
            except Exception as exc:  # noqa: BLE001 - one chat must not stop the rest
                if source == "daily":
                    daily[owner]["failed"] += 1
                log(f"knowledge: {chat_id} {source} failed: "
                    f"{type(exc).__name__}: {exc}")
                continue
            if source == "daily":
                summary = daily[owner]
                summary["chat_messages"] += int(stats.get("messages", 0) or 0)
                summary["batches"] += int(stats.get("batches", 0) or 0)
                summary["written"] += int(stats.get("written", 0) or 0)
                summary["failed"] += int(stats.get("failed", 0) or 0)
            status = stats.get("status")
            if entry.get("deleted") and status in {"ok", "empty"}:
                # Extraction reached the end of this deleted chat: cleanup
                # may now remove its files on the weekly pass.
                mark = getattr(self.chats_index, "mark_extracted", None)
                if callable(mark):
                    mark(chat_id)
            if status == "deferred":
                return False
            if status not in {"empty", "disabled"}:
                log(f"knowledge: {chat_id} {source} {status}: "
                    f"{stats.get('messages', 0)} message(s), "
                    f"{stats.get('batches', 0)} batch(es), "
                    f"{stats.get('written', 0)} entries")
        if source == "daily":
            for owner, summary in sorted(daily.items()):
                self._write_daily_worklog(owner, summary)
        return True

    # -- weekly file cleanup ------------------------------------------------ #

    def _cleanup_due(self, now: datetime | None = None) -> bool:
        """True on the configured cleanup weekday at or after its clock."""
        return self._weekly_due("last_cleanup", self.settings.cleanup_day,
                                self.settings.cleanup_at, now)

    def _cleanup(self) -> bool:
        """Delete files of finished deleted chats and remove duplicates.

        No model call is made. The duplicate check removes repeated active
        knowledge entries and exact duplicate records/aliases.
        """
        try:
            stats = cleanup_deleted_chats(self.userdata, self.chats_index)
            if stats["chats"] or stats["failed"]:
                log(f"cleanup: {stats['chats']} chat(s), "
                    f"{stats['paths']} path(s), {stats['failed']} failed")
        except Exception as exc:  # noqa: BLE001 - the worker must not die
            log(f"cleanup: failed: {type(exc).__name__}: {exc}")
        if getattr(self.settings, "cleanup_dedupe", True):
            try:
                duplicates = dedupe_all(self.userdata, self.settings.groups)
            except Exception as exc:  # noqa: BLE001 - the worker must not die
                log(f"cleanup: duplicate check failed: "
                    f"{type(exc).__name__}: {exc}")
            else:
                removed = (duplicates.get("know_entries", 0)
                           or duplicates.get("records", 0)
                           or duplicates.get("aliases", 0))
                if removed:
                    log(f"cleanup: duplicates: "
                        f"{duplicates.get('know_entries', 0)} knowledge, "
                        f"{duplicates.get('records', 0)} record(s), "
                        f"{duplicates.get('aliases', 0)} alias(es) removed")
        return True

    def _extraction_entries(self) -> list[dict]:
        """Live chats plus deleted chats whose extraction is not done yet."""
        all_extractable = getattr(self.chats_index, "all_extractable", None)
        if callable(all_extractable):
            return all_extractable()
        return self.chats_index.all_live()

    def _service(self, chat_id: str) -> KnowledgeService:
        owner = owner_of(chat_id)
        root = self.userdata.knowledge(owner)
        group_stores = {
            group.key: KnowledgeStore(self.userdata.group_knowledge(group.key))
            for group in groups_for(owner, self.settings.groups)
        }
        return KnowledgeService(
            KnowledgeStore(root), self._get_provider(), chat_id,
            settings=self.settings,
            history=lambda: read_chat_history(self.userdata, chat_id),
            checkpoints=CheckpointStore(root),
            activity=self.activity,
            group_stores=group_stores,
        )

    def _get_provider(self) -> Any:
        with self._provider_lock:
            if self._provider is None:
                self._provider = self.provider_factory()
            return self._provider

    def _busy(self, chat_id: str) -> bool:
        chat = self.chats.peek(chat_id)
        if chat is None:
            return False
        session = chat.session
        check = getattr(session, "can_extract_knowledge", None)
        if callable(check):
            return not check()
        return bool(getattr(session, "busy", False))

    # -- weekly verification ------------------------------------------------ #

    def _verify(self) -> bool:
        """Re-check every owner's active entries against newer chat messages."""
        if not self._quiet():
            if "verify" not in self._deferred:
                self._deferred.add("verify")
                log("knowledge: weekly verify delayed (recent chat turn)")
            return False
        self._deferred.discard("verify")
        entries = self.chats_index.all_live()
        by_owner: dict[str, list[str]] = {}
        for entry in entries:
            chat_id = str(entry.get("id") or "")
            if not chat_id:
                continue
            by_owner.setdefault(owner_of(chat_id), []).append(chat_id)
        if not by_owner:
            return True
        log(f"knowledge: weekly verify over {len(by_owner)} user(s)")
        for owner, chat_ids in sorted(by_owner.items()):
            if self._stop.is_set() or not self._quiet():
                return False
            store = KnowledgeStore(self.userdata.knowledge(owner))
            if not store.entries():
                continue
            messages = self._messages(chat_ids)
            toolbox = self._verify_tools(owner)
            try:
                stats = verify_store(
                    store, self._get_provider(), messages,
                    toolbox=toolbox,
                    max_steps=int(self.settings.verify_max_steps),
                    max_entries=int(self.settings.verify_max_entries),
                )
            except Exception as exc:  # noqa: BLE001 - one user must not stop all
                log(f"knowledge: verify {owner} failed: "
                    f"{type(exc).__name__}: {exc}")
                continue
            log(f"knowledge: verify {owner}: {stats['checked']} checked, "
                f"{stats['updated']} updated, {stats['confirmed']} confirmed, "
                f"{stats['skipped']} skipped, {stats['failed']} failed")
            self._write_verify_worklog(owner, stats)
        # Shared group stores are checked once against all member chats.
        for group in sorted(self.settings.groups, key=lambda item: item.key):
            if self._stop.is_set() or not self._quiet():
                return False
            chat_ids = [chat_id for member in group.users
                        for chat_id in by_owner.get(member, [])]
            if not chat_ids:
                continue
            store = KnowledgeStore(self.userdata.group_knowledge(group.key))
            if not store.entries():
                continue
            try:
                stats = verify_store(
                    store, self._get_provider(), self._messages(chat_ids),
                    max_entries=int(self.settings.verify_max_entries),
                )
            except Exception as exc:  # noqa: BLE001 - one group must not stop all
                log(f"knowledge: verify group {group.name} failed: "
                    f"{type(exc).__name__}: {exc}")
                continue
            log(f"knowledge: verify group {group.name}: {stats['checked']} "
                f"checked, {stats['updated']} updated, "
                f"{stats['confirmed']} confirmed, {stats['skipped']} skipped, "
                f"{stats['failed']} failed")
        return True

    def _write_daily_worklog(self, owner: str,
                             summary: dict[str, int]) -> None:
        """One-line worklog for the daily catch-up pass."""
        if not self.settings.worklog:
            return
        try:
            write_worklog(
                AGENT_NAME,
                task=f"daily knowledge catch-up for {owner}",
                messages=[],
                stop_reason="ok",
                steps=int(summary.get("batches", 0)),
                extra={"source": "daily", **summary},
                user=owner,
            )
        except Exception as exc:  # noqa: BLE001 - a worklog must not stop the job
            log(f"knowledge: could not write daily worklog for {owner}: "
                f"{type(exc).__name__}: {exc}")

    def _write_verify_worklog(self, owner: str, stats: dict) -> None:
        """Detailed worklog for the weekly verify run of one user."""
        if not self.settings.worklog:
            return
        try:
            write_worklog(
                AGENT_NAME,
                task=f"weekly knowledge verify for {owner}",
                messages=list(stats.get("results") or []),
                stop_reason="ok",
                steps=int(stats.get("checked", 0)),
                extra={"source": "verify", "checked": stats["checked"],
                       "updated": stats["updated"],
                       "confirmed": stats["confirmed"],
                       "skipped": stats["skipped"],
                       "failed": stats["failed"],
                       "changes": list(stats.get("changes") or [])},
                user=owner,
            )
        except Exception as exc:  # noqa: BLE001 - a worklog must not stop the job
            log(f"knowledge: could not write verify worklog for {owner}: "
                f"{type(exc).__name__}: {exc}")

    def _verify_tools(self, owner: str) -> Any | None:
        """The verifier's tools for one owner; None keeps the plain check."""
        if owner in self._verify_toolboxes:
            return self._verify_toolboxes[owner]
        if self.workspace is None:
            self._verify_toolboxes[owner] = None
            return None
        try:
            box = build_verify_toolbox(
                self.workspace, self.tool_settings,
                web=bool(self.settings.verify_web),
                checks=bool(self.settings.verify_checks),
            )
            if box is not None and self.is_admin is not None:
                apply_user_scope(box, self.workspace, owner,
                                 bool(self.is_admin(owner)),
                                 self.settings.groups)
        except Exception as exc:  # noqa: BLE001 - plain verify still works
            log(f"knowledge: verify tools unavailable for {owner}: "
                f"{type(exc).__name__}: {exc}")
            box = None
        self._verify_toolboxes[owner] = box
        if box is not None and owner not in self._verify_noted:
            self._verify_noted.add(owner)
            log(f"knowledge: verify tools for {owner}: "
                f"{', '.join(box.names)}")
        return box

    def _messages(self, chat_ids: list[str]) -> list[dict]:
        """All usable messages for one owner's chats, oldest first."""
        combined: list[dict] = []
        for chat_id in chat_ids:
            try:
                combined.extend(read_chat_history(self.userdata, chat_id))
            except Exception as exc:  # noqa: BLE001 - skip an unreadable chat
                log(f"knowledge: verify could not read {chat_id}: "
                    f"{type(exc).__name__}: {exc}")
        combined.sort(key=lambda message: message_time(message) or 0.0)
        return combined

    # -- daily state -------------------------------------------------------- #

    def _clock(self) -> tuple[int, int] | None:
        return self._parse_clock(self.settings.daily_at)

    @staticmethod
    def _parse_clock(at: str) -> tuple[int, int] | None:
        text = str(at or "").strip()
        if not text:
            return None
        try:
            hour, minute = (int(part) for part in text.split(":", 1))
        except (TypeError, ValueError):
            return None
        return hour, minute

    def _daily_due(self) -> bool:
        clock = self._clock()
        if clock is None:
            return False
        hour, minute = clock
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < target:
            return False
        last = self._last_daily()
        return last is None or last < target.timestamp()

    def _verify_due(self, now: datetime | None = None) -> bool:
        """True on the configured weekday after the daily time, once a week."""
        return self._weekly_due("last_verify", self.settings.verify_day,
                                self.settings.daily_at, now)

    def _weekly_due(self, key: str, day: str, at: str,
                    now: datetime | None = None) -> bool:
        """True on `day` at or after `at`, once per week for state `key`."""
        day = str(day or "").strip().lower()
        if day not in WEEKDAYS:
            return False
        clock = self._parse_clock(at)
        if clock is None:
            return False
        hour, minute = clock
        moment = now or datetime.now()
        if moment.weekday() != WEEKDAYS.index(day):
            return False
        target = moment.replace(hour=hour, minute=minute, second=0,
                                microsecond=0)
        if moment < target:
            return False
        last = self._last(key)
        return last is None or last < target.timestamp()

    def _last_daily(self) -> float | None:
        return self._last("last_daily")

    def _last(self, key: str) -> float | None:
        with self._state_lock:
            try:
                payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _mark_daily(self) -> None:
        self._write_state("last_daily")

    def _mark_verify(self) -> None:
        self._write_state("last_verify")

    def _mark_cleanup(self) -> None:
        self._write_state("last_cleanup")

    def _write_state(self, key: str) -> None:
        with self._state_lock:
            try:
                payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            payload[key] = time.time()
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_name(self.state_path.name + ".tmp")
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temp, self.state_path)


__all__ = ["KnowledgeCatchup"]
