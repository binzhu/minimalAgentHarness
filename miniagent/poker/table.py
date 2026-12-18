"""The one shared multiplayer table.

The table owns who is seated, whose turn it is, turn timeouts, the delay
between hands, and settlement of each finished hand into `poker_player.json`.
All betting and payout rules live in `engine.py`; this module only drives it
and shapes a safe per-player view (nobody sees another player's hole cards
before showdown).
"""

from __future__ import annotations

import random
import threading
import time

from . import engine


def _describe(action: dict, pre: dict) -> str:
    kind = action.get("action")
    if kind == "fold":
        return "Fold"
    if kind == "check":
        return "Check"
    if kind == "call":
        paid = min(max(pre["hiBet"] - pre["bet"], 0), pre["stack"])
        return f"Call ${paid:,}"
    if kind == "raise":
        add = min(int(action.get("amount") or 0), pre["stack"])
        new_bet = pre["bet"] + add
        if pre["stack"] - add <= 0:
            return f"All-in ${new_bet:,}"
        return f"Raise to ${new_bet:,}"
    return ""


class Table:
    """Seats, hands, timeouts and views for the shared table."""

    def __init__(self, settings, store, clock=time.time, rng=None) -> None:
        self.settings = settings
        self.store = store
        self.clock = clock
        self.rng = rng or random.random
        self.lock = threading.RLock()
        # seat index -> player id, or None for an open seat
        self.seats: list[str | None] = [None] * int(settings.max_seats)
        self.waiting: list[str] = []
        self.leaving: set[str] = set()
        self.game: dict | None = None
        self.deadline: float | None = None
        self.showdown_at: float | None = None
        self.seat_actions: dict[int, str] = {}
        self.hand_counter = 0

    # -- public operations -------------------------------------------------- #

    def join(self, player_id: str) -> dict:
        with self.lock:
            self.tick()
            if player_id in self.seats:
                return {"ok": True, "seated": True,
                        "seat": self.seats.index(player_id)}
            if player_id in self.waiting:
                return {"ok": True, "seated": False, "waiting": True}
            self.leaving.discard(player_id)
            seated_count = sum(1 for p in self.seats if p) + len(self.waiting)
            if seated_count >= len(self.seats):
                return {"ok": False, "error": "Table is full."}
            self._ensure_playable(player_id)
            live = self.game is not None and self.game["state"]["street"] not in (
                "idle", "showdown")
            if live:
                self.waiting.append(player_id)
                return {"ok": True, "seated": False, "waiting": True}
            self._seat_player(player_id)
            self.tick()
            return {"ok": True, "seated": player_id in self.seats,
                    "seat": self.seats.index(player_id)
                    if player_id in self.seats else -1,
                    "waiting": player_id in self.waiting}

    def leave(self, player_id: str) -> dict:
        with self.lock:
            self.tick()
            if player_id in self.waiting:
                self.waiting.remove(player_id)
                return {"ok": True}
            if player_id not in self.seats:
                return {"ok": True}
            live = self.game is not None and self.game["state"]["street"] not in (
                "idle", "showdown")
            if not live:
                self._unseat(player_id)
                return {"ok": True}
            seat = self.seats.index(player_id)
            st = self.game["state"]
            if (st["street"] != "showdown"
                    and seat in self._in_hand_seats()):
                self._apply(seat, {"action": "fold"})
            self.leaving.add(player_id)
            return {"ok": True}

    def act(self, player_id: str, action: dict) -> dict:
        with self.lock:
            self.tick()
            if self.game is None:
                return {"ok": False, "error": "No hand in progress."}
            if player_id not in self.seats:
                return {"ok": False, "error": "You are not seated."}
            seat = self.seats.index(player_id)
            if self.game["state"]["actor"] != seat:
                return {"ok": False, "error": "Not your turn."}
            return self._apply(seat, action)

    def tick(self) -> None:
        """Advance time-driven state: start hands, timeouts, next hand."""
        with self.lock:
            now = self.clock()
            if self.game is None or self.game["state"]["street"] == "idle":
                self._maybe_start_hand()
                return
            st = self.game["state"]
            if st["street"] == "showdown":
                if (self.showdown_at is not None
                        and now - self.showdown_at >=
                        float(self.settings.hand_delay_seconds)):
                    self._finish_round()
                return
            actor = st["actor"]
            if (actor is not None and self.deadline is not None
                    and float(self.settings.turn_seconds) > 0
                    and now >= self.deadline):
                la = engine.legal_actions(self.game, actor)
                self._apply(actor, {"action": "check"} if la.get("check")
                            else {"action": "fold"})

    # -- internals ---------------------------------------------------------- #

    def _seat_player(self, player_id: str) -> int:
        for i, pid in enumerate(self.seats):
            if pid is None:
                self.seats[i] = player_id
                return i
        return -1

    def _unseat(self, player_id: str) -> None:
        if player_id in self.seats:
            self.seats[self.seats.index(player_id)] = None
        self.leaving.discard(player_id)

    def _ensure_playable(self, player_id: str) -> None:
        balance = self.store.balance(player_id)
        if balance <= 0:
            top_up = int(self.settings.top_up)
            if top_up > 0:
                self.store.set_balance(player_id, top_up)

    def _in_hand_seats(self) -> list[int]:
        st = self.game["state"]
        return [i for i, s in enumerate(st["seats"])
                if not s["out"] and not s["folded"]]

    def _maybe_start_hand(self) -> None:
        # seat waiting players into free seats
        while self.waiting:
            pid = self.waiting[0]
            seat = self._seat_player(pid)
            if seat < 0:
                break
            self.waiting.pop(0)
            self._ensure_playable(pid)
        seated = [(i, pid) for i, pid in enumerate(self.seats)
                  if pid is not None and pid not in self.leaving]
        if len(seated) < int(self.settings.min_players):
            self.game = None
            self.deadline = None
            self.showdown_at = None
            return
        names = []
        for pid in self.seats:
            row = self.store.get(pid) if pid else None
            names.append(str(row["name"]) if row else "Open seat")
        game = engine.create_game(
            num_seats=len(self.seats), names=names,
            sb=int(self.settings.sb), bb=int(self.settings.bb),
            stack=int(self.settings.start_stack), rng=self.rng,
            multiplayer=True,
        )
        st = game["state"]
        for i, seat in enumerate(st["seats"]):
            pid = self.seats[i]
            if pid is None or pid in self.leaving:
                seat["stack"] = 0
                seat["out"] = True
            else:
                seat["stack"] = self.store.balance(pid)
                seat["out"] = seat["stack"] <= 0
        # keep the hand number increasing across engine restarts
        st["handNumber"] = self.hand_counter
        if not engine.new_hand(game):
            self.game = None
            self.deadline = None
            return
        self.hand_counter = st["handNumber"]
        self.game = game
        self.seat_actions = {}
        self.showdown_at = None
        self.deadline = self._deadline_for_current_actor()

    def _finish_round(self) -> None:
        for pid in list(self.leaving):
            self._unseat(pid)
        self.game = None
        self.deadline = None
        self.showdown_at = None
        self.seat_actions = {}
        self._maybe_start_hand()

    def _deadline_for_current_actor(self) -> float | None:
        if self.game is None:
            return None
        if self.game["state"]["actor"] is None:
            return None
        seconds = float(self.settings.turn_seconds)
        if seconds <= 0:
            return None
        return self.clock() + seconds

    def _apply(self, seat: int, action: dict) -> dict:
        st = self.game["state"]
        pre = {
            "bet": st["seats"][seat]["bet"],
            "stack": st["seats"][seat]["stack"],
            "hiBet": max((x["bet"] for x in st["seats"]), default=0),
        }
        res = engine.act(self.game, seat, action)
        if not res.get("ok"):
            return res
        text = _describe(action, pre)
        if text:
            self.seat_actions[seat] = text
        if st["street"] == "showdown":
            self._settle()
        else:
            self.deadline = self._deadline_for_current_actor()
        return res

    def _settle(self) -> None:
        """Write each seat's stack back to the balance file; top up busts."""
        st = self.game["state"]
        top_up = int(self.settings.top_up)
        for i, pid in enumerate(self.seats):
            if pid is None:
                continue
            stack = int(st["seats"][i]["stack"])
            if stack <= 0 and top_up > 0 and pid not in self.leaving:
                stack = top_up
                st["seats"][i]["stack"] = top_up
                engine.log_line(self.game,
                                f"{st['seats'][i]['name']} is out of chips and "
                                f"rebuying for {top_up}.")
            self.store.set_balance(pid, stack)
        self.showdown_at = self.clock()
        self.deadline = None

    # -- view --------------------------------------------------------------- #

    def view(self, player_id: str, name: str, balance: int) -> dict:
        """A snapshot safe to send to this one player.

        The viewer's seat is always index 0, so the browser UI can reuse its
        single-player seat layout. Other players' hole cards are placeholders
        until showdown.
        """
        with self.lock:
            self.tick()
            if self.game is None:
                return self._idle_view(player_id, name, balance)
            st = self.game["state"]
            my_seat = self.seats.index(player_id) if player_id in self.seats else -1
            order = ([my_seat] + [i for i in range(len(self.seats))
                                  if i != my_seat]
                     if my_seat >= 0 else list(range(len(self.seats))))
            index_of = {old: new for new, old in enumerate(order)}
            showdown = st["street"] == "showdown" and st["lastResult"] is not None
            genuine = showdown and not st["lastResult"].get("folded")
            seats = []
            for old in order:
                s = dict(st["seats"][old])
                s["hole"] = list(s["hole"])
                if old != my_seat:
                    if genuine and not s["folded"] and len(s["hole"]) == 2:
                        pass  # reveal at a real showdown
                    elif showdown or not s["hole"]:
                        s["hole"] = []
                    else:
                        s["hole"] = ["??", "??"]
                seats.append(s)
            last_result = None
            if st["lastResult"] is not None:
                last_result = _remap_result(st["lastResult"], index_of)
            actor = st["actor"]
            legal = (engine.legal_actions(self.game, my_seat)
                     if my_seat >= 0 else {"canAct": False})
            return {
                "you": {
                    "id": player_id, "name": name,
                    "seat": index_of.get(my_seat, -1),
                    "balance": self.store.balance(player_id),
                    "seated": my_seat >= 0,
                    "waiting": player_id in self.waiting,
                    "seated_count": sum(1 for p in self.seats if p),
                    "min_players": int(self.settings.min_players),
                    "max_seats": int(self.settings.max_seats),
                },
                "state": {
                    "seats": seats,
                    "board": list(st["board"]),
                    "pot": st["pot"],
                    "street": st["street"],
                    "actor": index_of.get(actor) if actor is not None else None,
                    "button": index_of.get(st["button"], 0),
                    "sbSeat": (index_of.get(st["sbSeat"])
                               if st["sbSeat"] is not None else None),
                    "bbSeat": (index_of.get(st["bbSeat"])
                               if st["bbSeat"] is not None else None),
                    "raiseInc": st["raiseInc"],
                    "raisesThisRound": st["raisesThisRound"],
                    "actionSeq": st["actionSeq"],
                    "lastRaiseSeq": st["lastRaiseSeq"],
                    "handNumber": st["handNumber"],
                    "log": list(st["log"]),
                    "gameOver": False,
                    "lastResult": last_result,
                    "numSeats": st["numSeats"],
                    "activeSeats": [index_of[i] for i in st["activeSeats"]
                                    if i in index_of],
                    "remainingAi": 0,
                },
                "legal": legal,
                "seatActions": {str(index_of[s]): text
                                for s, text in self.seat_actions.items()
                                if s in index_of},
                "table": {
                    "sb": int(self.settings.sb),
                    "bb": int(self.settings.bb),
                    "start_stack": int(self.settings.start_stack),
                    "top_up": int(self.settings.top_up),
                    "turn_seconds": int(self.settings.turn_seconds),
                    "hand_delay_seconds": int(self.settings.hand_delay_seconds),
                },
            }

    def _idle_view(self, player_id: str, name: str, balance: int) -> dict:
        seated = player_id in self.seats
        my_seat = self.seats.index(player_id) if seated else -1
        order = ([my_seat] + [i for i in range(len(self.seats))
                              if i != my_seat]
                 if my_seat >= 0 else list(range(len(self.seats))))
        index_of = {old: new for new, old in enumerate(order)}
        seats = []
        for old in order:
            pid = self.seats[old]
            row = self.store.get(pid) if pid else None
            is_me = pid == player_id
            seats.append({
                "name": str(row["name"]) if row else "Open seat",
                "stack": int(row["balance"]) if row and not is_me else balance,
                "hole": [], "bet": 0, "total": 0,
                "folded": False, "acted": False, "allIn": False,
                "out": pid is None,
                "raisesThisRound": 0, "lastActionSeq": 0,
            })
        return {
            "you": {
                "id": player_id, "name": name,
                "seat": index_of.get(my_seat, -1),
                "balance": balance, "seated": seated,
                "waiting": player_id in self.waiting,
                "seated_count": sum(1 for p in self.seats if p),
                "min_players": int(self.settings.min_players),
                "max_seats": int(self.settings.max_seats),
            },
            "state": {
                "seats": seats, "board": [], "pot": 0, "street": "idle",
                "actor": None, "button": 0, "sbSeat": None, "bbSeat": None,
                "raiseInc": 0, "raisesThisRound": 0, "actionSeq": 0,
                "lastRaiseSeq": 0, "handNumber": 0, "log": [],
                "gameOver": False, "lastResult": None,
                "numSeats": len(self.seats), "activeSeats": [],
                "remainingAi": 0,
            },
            "legal": {"canAct": False},
            "seatActions": {},
            "table": {
                "sb": int(self.settings.sb), "bb": int(self.settings.bb),
                "start_stack": int(self.settings.start_stack),
                "top_up": int(self.settings.top_up),
                "turn_seconds": int(self.settings.turn_seconds),
                "hand_delay_seconds": int(self.settings.hand_delay_seconds),
            },
        }


def _remap_result(result: dict, index_of: dict[int, int]) -> dict:
    out = dict(result)
    out["winners"] = [index_of[w] for w in result.get("winners", [])
                      if w in index_of]
    if isinstance(result.get("winner"), int) and result["winner"] >= 0:
        out["winner"] = index_of.get(result["winner"], -1)
    else:
        out["winner"] = -1
    hands = result.get("hands")
    if isinstance(hands, dict):
        out["hands"] = {str(index_of[int(k)]): v for k, v in hands.items()
                        if int(k) in index_of}
    pots = []
    for p in result.get("pots", []):
        q = dict(p)
        q["winners"] = [index_of[w] for w in p.get("winners", [])
                        if w in index_of]
        pots.append(q)
    out["pots"] = pots
    if isinstance(result.get("reveal"), dict):
        rv = dict(result["reveal"])
        rv["winnerSeat"] = index_of.get(rv.get("winnerSeat"), -1)
        rv["loserSeat"] = index_of.get(rv.get("loserSeat"), -1)
        out["reveal"] = rv
    return out
