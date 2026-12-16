"""Startup and daily catch-up for scheduled knowledge extraction.

This is not a cron chat job: it produces no message and needs no chat turn. It
walks live chats, skips any with an active session, and lets each chat's
KnowledgeService process messages after its last successful checkpoint. The
first pass for a chat has no checkpoint, so it processes the whole history once.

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

from ..config import KnowledgeSettings
from ..knowledge.checkpoint import CheckpointStore
from ..knowledge.service import KnowledgeService
from ..knowledge.store import KnowledgeStore
from ..log import log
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
                 activity: Any | None = None) -> None:
        self.userdata = userdata
        self.chats_index = chats_index
        self.chats = chats
        self.provider_factory = provider_factory
        self.settings = settings
        self.activity = activity
        self._deferred: set[str] = set()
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
        entries = self.chats_index.all_live()
        if not entries:
            return True
        log(f"knowledge: {source} catch-up over {len(entries)} chat(s)")
        for entry in entries:
            if self._stop.is_set():
                return False
            if not self._quiet():
                return False
            chat_id = str(entry.get("id") or "")
            if not chat_id:
                continue
            if self._busy(chat_id):
                log(f"knowledge: {chat_id} {source} skipped (chat is busy)")
                continue
            try:
                stats = self._service(chat_id).extract_chat(source=source)
            except Exception as exc:  # noqa: BLE001 - one chat must not stop the rest
                log(f"knowledge: {chat_id} {source} failed: "
                    f"{type(exc).__name__}: {exc}")
                continue
            status = stats.get("status")
            if status == "deferred":
                return False
            if status not in {"empty", "disabled"}:
                log(f"knowledge: {chat_id} {source} {status}: "
                    f"{stats.get('messages', 0)} message(s), "
                    f"{stats.get('batches', 0)} batch(es), "
                    f"{stats.get('written', 0)} entries")
        return True

    def _service(self, chat_id: str) -> KnowledgeService:
        owner = owner_of(chat_id)
        root = self.userdata.knowledge(owner)
        return KnowledgeService(
            KnowledgeStore(root), self._get_provider(), chat_id,
            settings=self.settings,
            history=lambda: read_chat_history(self.userdata, chat_id),
            checkpoints=CheckpointStore(root),
            activity=self.activity,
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

    # -- daily state -------------------------------------------------------- #

    def _daily_due(self) -> bool:
        at = str(self.settings.daily_at or "").strip()
        if not at:
            return False
        try:
            hour, minute = (int(part) for part in at.split(":", 1))
        except (TypeError, ValueError):
            return False
        now = datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if now < target:
            return False
        last = self._last_daily()
        return last is None or last < target.timestamp()

    def _last_daily(self) -> float | None:
        with self._state_lock:
            try:
                payload = json.loads(self.state_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
        value = payload.get("last_daily") if isinstance(payload, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _mark_daily(self) -> None:
        with self._state_lock:
            payload = {"last_daily": time.time()}
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_name(self.state_path.name + ".tmp")
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temp, self.state_path)


__all__ = ["KnowledgeCatchup"]
