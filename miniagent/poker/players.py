"""`poker_player.json`: one balance row per poker player.

A player does not need an agent account in `config/users.json`. The row is
added the first time a person arrives at the poker page, matched by the
Google sign-in (`subject`, then verified email) or by the normal login user
id. The id here is private to poker:

* `g<google sub>` for a Google sign-in that has no agent account,
* `u<user id>` for a signed-in agent user (`users.json`).
"""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

_SAFE_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class PokerPlayerStore:
    """The players file. One JSON object, written atomically on each change."""

    VERSION = 1

    def __init__(self, path: Path | str, start_balance: int = 10000) -> None:
        self.path = Path(path)
        self.start_balance = int(start_balance)
        self._lock = threading.RLock()
        self._players: dict[str, dict] = {}
        self._load()

    # -- reading ----------------------------------------------------------- #

    def all(self) -> list[dict]:
        with self._lock:
            return [dict(p) for p in self._players.values()]

    def get(self, player_id: str | None) -> dict | None:
        if not player_id:
            return None
        with self._lock:
            row = self._players.get(player_id)
            return dict(row) if row is not None else None

    def balance(self, player_id: str) -> int:
        row = self.get(player_id)
        return int(row["balance"]) if row else 0

    # -- writing ----------------------------------------------------------- #

    def find_google(self, subject: str = "", email: str = "") -> dict | None:
        """The player already linked to this Google identity, if any."""
        with self._lock:
            sub = (subject or "").strip()
            mail = (email or "").strip().lower()
            for row in self._players.values():
                if sub and row.get("subject") == sub:
                    return dict(row)
            if mail:
                for row in self._players.values():
                    if str(row.get("email") or "").lower() == mail:
                        return dict(row)
        return None

    def ensure_google(self, identity: dict, email_verified: bool = False) -> dict:
        """Find or add the player a Google sign-in names.

        A new player gets `start_balance`. The balance of an existing player
        never changes here.
        """
        subject = str(identity.get("subject") or "").strip()
        email = str(identity.get("email") or "").strip()
        name = str(identity.get("name") or "").strip() or email or "Google user"
        if not subject:
            raise ValueError("Google returned no subject id")
        with self._lock:
            row = self.find_google(subject, email if email_verified else "")
            if row is not None:
                changed = False
                if subject and row.get("subject") != subject and not row.get("subject"):
                    row["subject"] = subject
                    changed = True
                if name and name != row.get("name") and not row.get("name"):
                    row["name"] = name
                    changed = True
                if email and email != row.get("email") and not row.get("email"):
                    row["email"] = email
                    changed = True
                if changed:
                    self._players[row["id"]] = row
                    self._save()
                return dict(row)
            base = "g" + re.sub(r"[^a-z0-9]", "", subject.lower())[:56]
            if not _SAFE_ID.match(base):
                base = "g" + re.sub(r"[^a-z0-9]", "", email.lower())[:56]
            player_id = self._unique_id(base or "goog")
            row = {
                "id": player_id, "name": name[:120], "email": email[:200],
                "subject": subject[:255], "balance": self.start_balance,
            }
            self._players[player_id] = row
            self._save()
            return dict(row)

    def ensure_user(self, user: dict) -> dict:
        """Find or add the poker player behind a normal `users.json` account."""
        user_id = str(user.get("id") or "").strip().lower()
        if not user_id:
            raise ValueError("a poker player needs a user id")
        player_id = "u" + re.sub(r"[^a-z0-9_-]", "", user_id)[:60]
        with self._lock:
            row = self._players.get(player_id)
            if row is None:
                row = {
                    "id": player_id,
                    "name": str(user.get("name") or user_id)[:120],
                    "email": str(user.get("email") or "")[:200],
                    "subject": str(user.get("subject") or "")[:255],
                    "balance": self.start_balance,
                }
                self._players[player_id] = row
                self._save()
            return dict(row)

    def set_balance(self, player_id: str, balance: int) -> dict:
        with self._lock:
            row = self._players.get(player_id)
            if row is None:
                raise KeyError(player_id)
            row["balance"] = max(0, int(balance))
            self._save()
            return dict(row)

    # -- file -------------------------------------------------------------- #

    def _unique_id(self, base: str) -> str:
        candidate = base
        n = 2
        while candidate in self._players:
            candidate = f"{base}-{n}"
            n += 1
        return candidate

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        players = payload.get("players") if isinstance(payload, dict) else None
        rows = players if isinstance(players, list) else (
            list(players.values()) if isinstance(players, dict) else [])
        for row in rows:
            if not isinstance(row, dict):
                continue
            player_id = str(row.get("id") or "").strip().lower()
            if not _SAFE_ID.match(player_id):
                continue
            try:
                balance = max(0, int(row.get("balance") or 0))
            except (TypeError, ValueError):
                balance = self.start_balance
            self._players[player_id] = {
                "id": player_id,
                "name": str(row.get("name") or player_id)[:120],
                "email": str(row.get("email") or "")[:200],
                "subject": str(row.get("subject") or "")[:255],
                "balance": balance,
            }

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION,
                   "players": self._players}
        temp = self.path.with_name(self.path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        os.replace(temp, self.path)
