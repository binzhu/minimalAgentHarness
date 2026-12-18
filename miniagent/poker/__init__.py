"""Online multiplayer Texas Hold'em: server-side rules, balances and table.

The browser game under `projects/poker/` stays as it is for single player.
This package is the Python side of the multi-player mode only:

* `cards`   — deck shuffling and hand evaluation (pure functions),
* `engine`  — the hold'em state machine: betting, side pots, payouts,
* `players` — `poker_player.json`, one balance per signed-in player,
* `table`   — the shared table: seats, turns, timeouts, settlement,
* `service` — the one object the server routes call.
"""

from .service import PokerService
from .players import PokerPlayerStore

__all__ = ["PokerService", "PokerPlayerStore"]
