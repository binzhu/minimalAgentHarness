"""Shared chat-activity clock for background model work.

A chat Session calls `start_turn` when a user turn begins and `end_turn` when
the turn (and its post-turn compaction) ends. Background workers ask
`is_quiet()` before calling a model: quiet means no turn is running and the
last one ended at least `quiet_seconds` ago for any user. The last end time is
saved to a small JSON file so a restart still respects a recent conversation.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path


class TurnActivity:
    """Thread-safe record of active chat turns and the last turn's end."""

    def __init__(self, quiet_seconds: float = 900.0,
                 state_path: Path | str | None = None) -> None:
        self.quiet_seconds = max(0.0, float(quiet_seconds))
        self.state_path = Path(state_path) if state_path is not None else None
        self._lock = threading.Lock()
        self._active = 0
        self._last_end = self._load()

    # -- turn hooks --------------------------------------------------------- #

    def start_turn(self) -> None:
        with self._lock:
            self._active += 1

    def end_turn(self, now: float | None = None) -> None:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            self._active = max(0, self._active - 1)
            self._last_end = stamp
            self._save_locked()

    # -- gate --------------------------------------------------------------- #

    @property
    def active_turns(self) -> int:
        with self._lock:
            return self._active

    @property
    def last_turn_end(self) -> float | None:
        with self._lock:
            return self._last_end

    def is_quiet(self, now: float | None = None) -> bool:
        """True when background work may call a model now."""
        if self.quiet_seconds <= 0:
            return True
        with self._lock:
            if self._active > 0:
                return False
            last = self._last_end
        if last is None:
            return True
        stamp = time.time() if now is None else float(now)
        return stamp - last >= self.quiet_seconds

    def quiet_remaining(self, now: float | None = None) -> float:
        """Seconds until `is_quiet()` can be true (0 when already quiet)."""
        if self.quiet_seconds <= 0:
            return 0.0
        with self._lock:
            if self._active > 0:
                return self.quiet_seconds
            last = self._last_end
        if last is None:
            return 0.0
        stamp = time.time() if now is None else float(now)
        return max(0.0, self.quiet_seconds - (stamp - last))

    # -- state -------------------------------------------------------------- #

    def _load(self) -> float | None:
        if self.state_path is None:
            return None
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        value = payload.get("last_turn_end") if isinstance(payload, dict) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    def _save_locked(self) -> None:
        if self.state_path is None:
            return
        payload = {"version": 1, "last_turn_end": self._last_end}
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.state_path.with_name(self.state_path.name + ".tmp")
            temp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(temp, self.state_path)
        except OSError:
            pass  # best effort: the in-memory timestamp still gates this run


__all__ = ["TurnActivity"]
