"""Pure no-limit hold'em state machine, ported from `projects/poker/js/engine.js`.

No HTTP, no timers, no storage: the table manager drives it. State is one
plain dict (`game["state"]`) with the same field names the browser engine
uses, so the browser UI can render a server snapshot without changes.

Differences from the browser engine (single player only):
* `multiplayer=True` turns off the single-player game-over checks; a seat
  reaching 0 chips is simply "out" for the next hand.
"""

from __future__ import annotations

import random

from . import cards as deck_mod

MAX_LOG = 500


def create_game(num_seats: int = 2, names: list[str] | None = None,
                sb: int = 2, bb: int = 4, stack: int = 10000,
                rng=None, multiplayer: bool = False) -> dict:
    rng = rng or random.random
    names = names or []
    seats = []
    for i in range(num_seats):
        seats.append({
            "name": names[i] if i < len(names) and names[i] else
                    ("You" if i == 0 else f"Player {i}"),
            "stack": stack, "hole": [], "bet": 0, "total": 0,
            "folded": False, "acted": False, "allIn": False, "out": False,
            "raisesThisRound": 0, "lastActionSeq": 0,
        })
    game = {
        "rng": rng,
        "sbSize": sb,
        "bbSize": bb,
        "startStack": stack,
        "multiplayer": multiplayer,
        "lastSeat": 0,
        "state": {
            "seats": seats, "deck": [], "deckPos": 0,
            "sbSize": sb, "bbSize": bb, "board": [], "pot": 0,
            "street": "idle", "actor": None, "button": 0,
            "sbSeat": None, "bbSeat": None, "raiseInc": 0,
            "raisesThisRound": 0, "actionSeq": 0, "lastRaiseSeq": 0,
            "handNumber": 0, "log": [], "gameOver": False,
            "lastResult": None, "numSeats": num_seats,
            "activeSeats": [], "remainingAi": 0, "gameOverWinner": None,
        },
    }
    return game


def _log(game: dict, text: str) -> None:
    log = game["state"]["log"]
    log.append(f"Hand #{game['state']['handNumber']}: {text}")
    if len(log) > MAX_LOG:
        del log[: len(log) - MAX_LOG]


def log_line(game: dict, text: str) -> None:
    """Append a line to the hand history (used by the table for rebuys)."""
    _log(game, text)


def _is_live(seat: dict) -> bool:
    return not seat["out"] and seat["stack"] > 0


def _refresh_active(game: dict) -> None:
    st = game["state"]
    st["activeSeats"] = []
    ai = 0
    for i, s in enumerate(st["seats"]):
        s["out"] = s["stack"] <= 0
        if not s["out"]:
            st["activeSeats"].append(i)
            if i > 0:
                ai += 1
    st["remainingAi"] = ai


def _live_seats(game: dict) -> list[int]:
    st = game["state"]
    return [i for i, s in enumerate(st["seats"]) if _is_live(s)]


def _next_seat(game: dict, frm: int) -> int:
    seats = game["state"]["seats"]
    n = len(seats)
    for k in range(1, n + 1):
        i = (frm + k) % n
        if _is_live(seats[i]):
            return i
    return frm


def _hand_players(game: dict) -> list[int]:
    st = game["state"]
    return [i for i, s in enumerate(st["seats"])
            if not s["out"] and not s["folded"]]


def _actors_in_hand(game: dict) -> list[int]:
    st = game["state"]
    return [i for i in _hand_players(game) if not st["seats"][i]["allIn"]]


def _can_bet_street(game: dict) -> bool:
    return len(_actors_in_hand(game)) >= 2


def _highest_bet(game: dict) -> int:
    return max((s["bet"] for s in game["state"]["seats"]), default=0)


def _total_bets(game: dict) -> int:
    return sum(s["bet"] for s in game["state"]["seats"])


def _draw(game: dict) -> str:
    st = game["state"]
    card = st["deck"][st["deckPos"]]
    st["deckPos"] += 1
    return card


def to_call(game: dict, seat: int) -> int:
    st = game["state"]
    return max(0, _highest_bet(game) - st["seats"][seat]["bet"])


def _min_raise_total(game: dict) -> int:
    return _highest_bet(game) + game["state"]["raiseInc"]


def legal_actions(game: dict, seat: int) -> dict:
    st = game["state"]
    seats = st["seats"]
    if seat is None or seat < 0 or seat >= len(seats):
        return {"canAct": False}
    s = seats[seat]
    tc = to_call(game, seat)
    can_act = (st["actor"] == seat and not st["gameOver"]
               and st["street"] not in ("showdown", "idle")
               and not s["folded"] and not s["out"])
    out = {
        "canAct": can_act,
        "fold": can_act,
        "check": can_act and tc == 0,
        "call": can_act and tc > 0,
        "callAmount": min(tc, s["stack"]),
        "canRaise": can_act and s["stack"] > tc,
        "minRaiseAdditional": 0,
        "maxRaiseAdditional": s["stack"] if can_act else 0,
    }
    if out["canRaise"]:
        min_add = _min_raise_total(game) - s["bet"]
        out["minRaiseAdditional"] = min(min_add, s["stack"])
        out["minRaiseAdditional"] = max(out["minRaiseAdditional"],
                                        st["raiseInc"])
    return out


def _validate(game: dict, seat: int, action: dict) -> str | None:
    st = game["state"]
    seats = st["seats"]
    if seat is None or seat < 0 or seat >= len(seats):
        return "No such seat."
    s = seats[seat]
    if st["gameOver"]:
        return "Game is over — start a new game."
    if st["street"] in ("showdown", "idle"):
        return "No hand in progress."
    if st["actor"] != seat:
        return "Not your turn."
    if s["folded"]:
        return "You have folded."
    kind = action.get("action")
    tc = to_call(game, seat)
    if kind == "fold":
        return None
    if kind == "check":
        return None if tc == 0 else f"You must call {tc} or fold."
    if kind == "call":
        return None
    if kind == "raise":
        amount = action.get("amount")
        if not isinstance(amount, (int, float)) or isinstance(amount, bool) \
                or amount <= 0 or amount > s["stack"]:
            return "Invalid raise amount."
        amount = int(amount)
        if s["stack"] <= tc:
            return "You cannot raise — your remaining stack only covers the call."
        new_bet = s["bet"] + amount
        is_all_in = amount == s["stack"]
        if not is_all_in and new_bet < _min_raise_total(game):
            return f"Raise too small: minimum bet is {_min_raise_total(game)}."
        return None
    return f"Unknown action: {kind}"


def _pay(s: dict, n: int) -> int:
    n = min(n, s["stack"])
    s["stack"] -= n
    s["bet"] += n
    s["total"] += n
    return n


def act(game: dict, seat: int, action: dict) -> dict:
    err = _validate(game, seat, action)
    if err:
        return {"ok": False, "error": err}
    st = game["state"]
    s = st["seats"][seat]
    game["lastSeat"] = seat
    tc = to_call(game, seat)
    kind = action["action"]

    st["actionSeq"] += 1
    s["lastActionSeq"] = st["actionSeq"]

    if kind == "fold":
        s["folded"] = True
        s["acted"] = True
        _log(game, f"{s['name']} folds.")
        standing = _hand_players(game)
        if len(standing) <= 1:
            _end_hand_by_fold(game, standing[0], seat)
        else:
            game["lastSeat"] = seat
            _after_action(game)
        return {"ok": True}

    if kind == "check":
        s["acted"] = True
        _log(game, f"{s['name']} checks.")
    elif kind == "call":
        paid = _pay(s, tc)
        s["acted"] = True
        if s["stack"] == 0 and tc > 0:
            s["allIn"] = True
        _log(game, f"{s['name']} " + (
            f"calls all-in for {paid}." if s["stack"] == 0
            else f"calls {paid}."))
    elif kind == "raise":
        add = min(int(action["amount"]), s["stack"])
        old_bet = s["bet"]
        before_high = _highest_bet(game)
        _pay(s, add)
        s["acted"] = True
        new_bet = s["bet"]
        if new_bet > before_high:
            inc = new_bet - before_high
            if inc > st["raiseInc"]:
                st["raiseInc"] = inc
            st["raisesThisRound"] += 1
            s["raisesThisRound"] += 1
            st["lastRaiseSeq"] = st["actionSeq"]
            for i in _hand_players(game):
                p = st["seats"][i]
                if not p["allIn"] and i != seat:
                    p["acted"] = False
        if s["stack"] == 0:
            s["allIn"] = True
            _log(game, f"{s['name']} goes all-in to {new_bet}.")
        else:
            _log(game, f"{s['name']} " + (
                f"bets {new_bet}." if old_bet == 0 else
                f"raises to {new_bet}."))
    st["actor"] = None
    return _after_action(game)


def _next_to_act(game: dict, after: int) -> int | None:
    st = game["state"]
    seats = st["seats"]
    n = len(seats)
    for k in range(1, n + 1):
        i = (after + k) % n
        s = seats[i]
        if s["out"] or s["folded"] or s["allIn"] or s["acted"]:
            continue
        return i
    return None


def _after_action(game: dict) -> dict:
    st = game["state"]
    actors = _actors_in_hand(game)
    all_acted = (len(actors) == 0
                 or all(st["seats"][i]["acted"] for i in actors))
    if len(_hand_players(game)) <= 1 or all_acted:
        _end_betting_round(game)
    else:
        nxt = _next_to_act(game, game["lastSeat"])
        if nxt is None:
            _end_betting_round(game)
        else:
            st["actor"] = nxt
    return {"ok": True}


def _collect_bets(game: dict) -> None:
    st = game["state"]
    st["pot"] += _total_bets(game)
    for s in st["seats"]:
        s["bet"] = 0


def _end_betting_round(game: dict) -> None:
    st = game["state"]
    _collect_bets(game)
    for s in st["seats"]:
        s["acted"] = False
        s["raisesThisRound"] = 0
        s["lastActionSeq"] = 0
    st["raiseInc"] = st["bbSize"]
    st["raisesThisRound"] = 0
    st["actionSeq"] = 0
    st["lastRaiseSeq"] = 0
    st["actor"] = None

    if st["street"] == "preflop":
        st["street"] = "flop"
        st["board"].extend([_draw(game), _draw(game), _draw(game)])
        _log(game, "Flop: " + " ".join(st["board"]))
        _finish_street_or_runout(game)
    elif st["street"] == "flop":
        st["street"] = "turn"
        st["board"].append(_draw(game))
        _log(game, "Turn: " + " ".join(st["board"]))
        _finish_street_or_runout(game)
    elif st["street"] == "turn":
        st["street"] = "river"
        st["board"].append(_draw(game))
        _log(game, "River: " + " ".join(st["board"]))
        _finish_street_or_runout(game)
    else:
        _showdown(game)


def _first_active_left_of_button(game: dict) -> int | None:
    st = game["state"]
    seats = st["seats"]
    n = len(seats)
    for k in range(1, n + 1):
        i = (st["button"] + k) % n
        s = seats[i]
        if not s["out"] and not s["folded"] and not s["allIn"]:
            return i
    return None


def _finish_street_or_runout(game: dict) -> None:
    st = game["state"]
    first = _first_active_left_of_button(game)
    if _can_bet_street(game) and first is not None:
        st["actor"] = first
        return
    st["actor"] = None
    guard = 0
    while st["street"] not in ("river", "showdown") and guard < 3:
        guard += 1
        if st["street"] == "flop":
            st["street"] = "turn"
            st["board"].append(_draw(game))
            _log(game, "Turn: " + " ".join(st["board"]))
        elif st["street"] == "turn":
            st["street"] = "river"
            st["board"].append(_draw(game))
            _log(game, "River: " + " ".join(st["board"]))
    if st["street"] == "river":
        _showdown(game)


def _build_pots(game: dict) -> list[dict]:
    st = game["state"]
    players = [{"seat": i, "total": s["total"]}
               for i, s in enumerate(st["seats"]) if s["total"] > 0]
    pots = []
    guard = 0
    while players and guard < 32:
        guard += 1
        min_total = min(p["total"] for p in players)
        if min_total <= 0:
            for p in players:
                st["seats"][p["seat"]]["stack"] += p["total"]
            break
        contributors = [p["seat"] for p in players]
        amount = 0
        for p in players:
            amount += min_total
            p["total"] -= min_total
        pots.append({"amount": amount, "contributors": contributors})
        players = [p for p in players if p["total"] > 0]
    return pots


def _award_pot(game: dict, amount: int, eligible: list[int]) -> dict | None:
    st = game["state"]
    if amount <= 0 or not eligible:
        return None
    seats = st["seats"]
    if len(eligible) == 1:
        seats[eligible[0]]["stack"] += amount
        return {"amount": amount, "winner": [eligible[0]], "split": False}
    best = -1
    for i in eligible:
        score = deck_mod.evaluate(
            seats[i]["hole"] + st["board"])["score"]
        if score > best:
            best = score
    winners = [i for i in eligible
               if deck_mod.evaluate(seats[i]["hole"] + st["board"])["score"]
               == best]
    share = amount // len(winners)
    rem = amount - share * len(winners)
    n = len(seats)

    def dist(a: int) -> int:
        return (a - st["button"]) % n

    order = sorted(winners, key=dist)
    for idx, w in enumerate(order):
        seats[w]["stack"] += share + (1 if idx < rem else 0)
    return {"amount": amount, "winner": winners,
            "split": len(winners) > 1}


def _showdown(game: dict) -> None:
    st = game["state"]
    seats = st["seats"]
    st["street"] = "showdown"
    st["actor"] = None
    st["sbSeat"] = None
    st["bbSeat"] = None

    in_hand = [i for i, s in enumerate(seats)
               if not s["out"] and not s["folded"]
               and s["hole"] and len(s["hole"]) == 2]
    hands = {i: deck_mod.evaluate(seats[i]["hole"] + st["board"])
             for i in in_hand}
    for i in in_hand:
        _log(game, f"Showdown: {seats[i]['name']} has {hands[i]['name']} "
                   f"({' '.join(hands[i]['best5'])}).")

    pots = _build_pots(game)
    awards = []
    for pot in pots:
        eligible = [i for i in pot["contributors"]
                    if not seats[i]["folded"] and not seats[i]["out"]
                    and i in hands]
        if not eligible:
            if len(in_hand) == 1:
                aw = _award_pot(game, pot["amount"], in_hand)
                awards.append({"amount": pot["amount"],
                               "winners": aw["winner"],
                               "split": aw["split"]})
                continue
            deepest = max(range(len(seats)),
                          key=lambda i2: seats[i2]["total"])
            seats[deepest]["stack"] += pot["amount"]
            awards.append({"amount": pot["amount"], "winners": [deepest],
                           "split": False, "refund": True})
            _log(game, f"Uncalled {pot['amount']} returned to "
                       f"{seats[deepest]['name']}.")
            continue
        aw = _award_pot(game, pot["amount"], eligible)
        if aw:
            awards.append({"amount": pot["amount"],
                           "winners": aw["winner"], "split": aw["split"]})
            names = " & ".join(seats[w]["name"] for w in aw["winner"])
            if len(pots) > 1 or len(aw["winner"]) > 1:
                _log(game, f"{names} " + (
                    "split" if len(aw["winner"]) > 1 else "wins")
                    + f" pot of {pot['amount']}.")
            else:
                _log(game, f"{names} wins pot of {pot['amount']}.")
    st["pot"] = 0
    winner_list = []
    for a in awards:
        for w in a["winners"]:
            if w not in winner_list:
                winner_list.append(w)
    st["lastResult"] = {
        "winners": winner_list,
        "amount": sum(a["amount"] for a in awards),
        "split": any(a["split"] for a in awards),
        "folded": False,
        "hands": hands,
        "pots": awards,
        "winner": winner_list[0] if len(winner_list) == 1 else -1,
    }
    _end_hand_check(game)


def _end_hand_by_fold(game: dict, winner: int, folder_seat: int) -> None:
    st = game["state"]
    seats = st["seats"]
    pool = st["pot"] + _total_bets(game)
    seats[winner]["stack"] += pool
    st["pot"] = 0
    for s in seats:
        s["bet"] = 0
    st["street"] = "showdown"
    st["actor"] = None
    st["sbSeat"] = None
    st["bbSeat"] = None
    st["lastResult"] = {
        "winner": winner, "winners": [winner], "amount": pool,
        "split": False, "folded": True, "hands": None,
        "pots": [{"amount": pool, "winners": [winner]}],
    }
    result = st["lastResult"]
    if (winner == 0 and folder_seat not in (None, 0)
            and len(st["board"]) >= 3
            and len(seats[0]["hole"]) == 2
            and seats[folder_seat]["hole"]
            and len(seats[folder_seat]["hole"]) == 2):
        w = deck_mod.evaluate(seats[0]["hole"] + st["board"])
        l = deck_mod.evaluate(seats[folder_seat]["hole"] + st["board"])
        result["reveal"] = {
            "winnerSeat": 0, "loserSeat": folder_seat,
            "winnerHand": {"name": w["name"], "best5": w["best5"]},
            "loserHand": {"name": l["name"], "best5": l["best5"]},
            "winnerWouldWin": w["score"] > l["score"],
            "tie": w["score"] == l["score"],
        }
    _log(game, f"{seats[winner]['name']} wins {pool} (uncontested).")
    _end_hand_check(game)


def _end_hand_check(game: dict) -> None:
    st = game["state"]
    _refresh_active(game)
    if game["multiplayer"]:
        return
    human_out = st["seats"][0]["stack"] <= 0
    all_ai_out = all(s["stack"] <= 0 for s in st["seats"][1:])
    if human_out or all_ai_out:
        st["gameOver"] = True
        if human_out:
            st["gameOverWinner"] = -1
            _log(game, "Game over — you are out of chips. The AIs win the match.")
        else:
            st["gameOverWinner"] = 0
            _log(game, "Game over — every AI is out. You win the match!")


def _post_blind(game: dict, seat: int, size: int, label: str) -> None:
    st = game["state"]
    s = st["seats"][seat]
    if s["stack"] <= 0:
        s["folded"] = False
        return
    paid = _pay(s, size)
    _log(game, f"{s['name']} posts {label} of {paid}.")
    if s["stack"] == 0:
        s["allIn"] = True
        _log(game, f"{s['name']} is all-in.")


def new_hand(game: dict) -> bool:
    st = game["state"]
    if st["gameOver"]:
        return False
    _refresh_active(game)
    live = _live_seats(game)
    if len(live) < 2:
        return False
    st["handNumber"] += 1
    if st["handNumber"] > 1:
        st["button"] = _next_seat(game, st["button"])
    # find next live after button properly (button could now be out)
    if not _is_live(st["seats"][st["button"]]):
        for k in range(1, st["numSeats"] + 1):
            i = (st["button"] + k) % st["numSeats"]
            if _is_live(st["seats"][i]):
                st["button"] = i
                break
    st["board"] = []
    st["pot"] = 0
    st["street"] = "preflop"
    st["raiseInc"] = st["bbSize"]
    st["raisesThisRound"] = 0
    st["actionSeq"] = 0
    st["lastRaiseSeq"] = 0
    st["lastResult"] = None
    for s in st["seats"]:
        s["bet"] = 0
        s["total"] = 0
        s["folded"] = False
        s["acted"] = False
        s["hole"] = []
        s["allIn"] = False
        s["raisesThisRound"] = 0
        s["lastActionSeq"] = 0
    st["deck"] = deck_mod.shuffle(deck_mod.make_deck(), game["rng"])
    st["deckPos"] = 0
    for i in live:
        st["seats"][i]["hole"].append(_draw(game))
        st["seats"][i]["hole"].append(_draw(game))
    sb = st["button"]
    bb = _next_seat(game, st["button"])
    st["sbSeat"] = sb
    st["bbSeat"] = bb
    _post_blind(game, sb, st["sbSize"], "small blind")
    _post_blind(game, bb, st["bbSize"], "big blind")
    _log(game, f"{st['seats'][sb]['name']} is on the button (SB).")
    utg = _next_seat(game, bb)
    if utg == sb or len(live) == 2:
        # heads-up: the button posts SB and acts first
        st["actor"] = sb
        game["lastSeat"] = sb
    elif _can_bet_street(game):
        st["actor"] = utg
    else:
        st["actor"] = None
        _end_betting_round(game)
        return True
    return True
