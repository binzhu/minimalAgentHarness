"""Poker service: the single object the server routes call.

Owns the balance file, the shared table, and the poker-only login sessions.
Nothing here knows about HTTP; the route handlers in `server.py` translate
requests into these calls.
"""

from __future__ import annotations

import json
import os
import secrets
import threading
import time
import urllib.parse
from dataclasses import replace
from pathlib import Path

from .players import PokerPlayerStore
from .table import Table

POKER_COOKIE_NAME = "miniagent_poker_session"
POKER_SESSION_TTL = 30 * 24 * 3600


class _TokenStore:
    """Opaque cookie tokens for poker-only players. Same idea as the agent's
    `LoginStore`, kept separate so a poker cookie can never name an agent
    account."""

    def __init__(self, path: Path | str, ttl: float = POKER_SESSION_TTL) -> None:
        self.path = Path(path)
        self.ttl = ttl
        self._lock = threading.Lock()
        self._tokens: dict[str, dict] = {}
        self._load()

    def create(self, player_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self._lock:
            self._tokens[token] = {"player_id": player_id, "created": time.time()}
            self._prune()
            self._save()
        return token

    def player_id(self, token: str | None) -> str | None:
        if not token:
            return None
        with self._lock:
            entry = self._tokens.get(token)
            if entry is None:
                return None
            if time.time() - float(entry.get("created") or 0) > self.ttl:
                self._tokens.pop(token, None)
                self._save()
                return None
            return str(entry.get("player_id") or "") or None

    def drop(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            if self._tokens.pop(token, None) is not None:
                self._save()

    def _prune(self) -> None:
        now = time.time()
        for token in [t for t, e in self._tokens.items()
                      if now - float(e.get("created") or 0) > self.ttl]:
            self._tokens.pop(token, None)

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        tokens = payload.get("sessions") if isinstance(payload, dict) else None
        if not isinstance(tokens, dict):
            return
        self._tokens = {
            token: {"player_id": str(entry.get("player_id") or ""),
                    "created": float(entry.get("created") or 0)}
            for token, entry in tokens.items()
            if isinstance(entry, dict) and entry.get("player_id")
        }
        self._prune()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "sessions": self._tokens}
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(payload, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(temp, 0o600)
        os.replace(temp, self.path)


class PokerService:
    """Balances, sessions and the shared table for multiplayer poker."""

    def __init__(self, settings, players_path: Path | str,
                 sessions_path: Path | str) -> None:
        self.settings = settings
        self.players = PokerPlayerStore(
            players_path, start_balance=int(settings.start_stack))
        self.table = Table(settings, self.players)
        self.sessions = _TokenStore(sessions_path)

    @property
    def enabled(self) -> bool:
        return bool(getattr(self.settings, "enabled", True))

    # -- identities --------------------------------------------------------- #

    def player_from_token(self, token: str | None) -> dict | None:
        player_id = self.sessions.player_id(token)
        return self.players.get(player_id) if player_id else None

    def player_from_user(self, user: dict) -> dict:
        """A normal signed-in agent user also plays poker; first visit adds
        their `poker_player.json` row."""
        return self.players.ensure_user(user)

    def player_from_google(self, identity: dict,
                           email_verified: bool = False) -> dict:
        return self.players.ensure_google(identity, email_verified)

    def create_session(self, player_id: str) -> str:
        return self.sessions.create(player_id)

    def drop_session(self, token: str | None) -> None:
        self.sessions.drop(token)

    # -- Google client ------------------------------------------------------ #

    def google_client(self, base_client):
        """The same OAuth client with the poker-only redirect URI."""
        if base_client is None or not self.enabled:
            return None
        configured = getattr(self.settings, "redirect", None)
        if configured:
            return replace(base_client, redirect_uri=configured)
        parts = urllib.parse.urlsplit(base_client.redirect_uri)
        path = "/poker/login/google"
        return replace(base_client,
                       redirect_uri=urllib.parse.urlunsplit(
                           (parts.scheme, parts.netloc, path, "", "")))

    # -- table calls -------------------------------------------------------- #

    def join(self, player_id: str) -> dict:
        return self.table.join(player_id)

    def leave(self, player_id: str) -> dict:
        return self.table.leave(player_id)

    def act(self, player_id: str, action: dict) -> dict:
        return self.table.act(player_id, action)

    def view(self, player: dict) -> dict:
        view = self.table.view(str(player["id"]), str(player["name"]),
                               int(player["balance"]))
        view["me"] = {"id": player["id"], "name": player["name"],
                      "balance": self.players.balance(str(player["id"]))}
        view["config"] = {
            "sb": int(self.settings.sb), "bb": int(self.settings.bb),
            "start_stack": int(self.settings.start_stack),
            "top_up": int(self.settings.top_up),
            "max_seats": int(self.settings.max_seats),
            "min_players": int(self.settings.min_players),
            "turn_seconds": int(self.settings.turn_seconds),
            "hand_delay_seconds": int(self.settings.hand_delay_seconds),
        }
        return view
