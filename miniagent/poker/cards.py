"""Deck and Texas Hold'em hand evaluation for the online table.

A direct port of `projects/poker/js/deck.js` and `evaluator.js` so both modes
score hands the same way.
"""

from __future__ import annotations

import random

RANK_CHARS = "23456789TJQKA"
SUITS = ("s", "h", "d", "c")

HAND_NAMES = ["", "High Card", "Pair", "Two Pair", "Three of a Kind",
              "Straight", "Flush", "Full House", "Four of a Kind",
              "Straight Flush"]


def make_deck() -> list[str]:
    return [rank + suit for suit in SUITS for rank in RANK_CHARS]


def shuffle(deck: list[str], rng=random.random) -> list[str]:
    for i in range(len(deck) - 1, 0, -1):
        j = int(rng() * (i + 1))
        deck[i], deck[j] = deck[j], deck[i]
    return deck


def _parse_card(card: str) -> tuple[int, str]:
    rank = RANK_CHARS.find(card[0].upper()) + 2
    if rank < 2:
        raise ValueError(f"bad card: {card}")
    return rank, card[1].lower()


def _score_of_5(cards: list[tuple[int, str]]) -> tuple[int, int, list[int]]:
    ranks = sorted((c[0] for c in cards), reverse=True)
    is_flush = all(c[1] == cards[0][1] for c in cards)
    unique = list(dict.fromkeys(ranks))
    straight_high = 0
    if len(unique) == 5:
        if all(unique[i - 1] - unique[i] == 1 for i in range(1, 5)):
            straight_high = unique[0]
        elif unique[0] == 14 and unique[1] == 5 and unique[4] == 2:
            straight_high = 5  # wheel A-2-3-4-5

    counts: dict[int, int] = {}
    for r in ranks:
        counts[r] = counts.get(r, 0) + 1
    groups = sorted(counts.items(), key=lambda kv: (-kv[1], -kv[0]))

    if straight_high and is_flush:
        category, tb = 9, [straight_high]
    elif groups[0][1] == 4:
        kicker = max(r for r in ranks if r != groups[0][0])
        category, tb = 8, [groups[0][0], kicker]
    elif groups[0][1] == 3 and groups[1][1] == 2:
        category, tb = 7, [groups[0][0], groups[1][0]]
    elif is_flush:
        category, tb = 6, list(ranks)
    elif straight_high:
        category, tb = 5, [straight_high]
    elif groups[0][1] == 3:
        kick = sorted((r for r in ranks if r != groups[0][0]), reverse=True)
        category, tb = 4, [groups[0][0], kick[0], kick[1]]
    elif groups[0][1] == 2 and groups[1][1] == 2:
        kicker = next(r for r in ranks
                      if r not in (groups[0][0], groups[1][0]))
        category, tb = 3, [groups[0][0], groups[1][0], kicker]
    elif groups[0][1] == 2:
        ks = sorted((r for r in ranks if r != groups[0][0]), reverse=True)
        category, tb = 2, [groups[0][0], ks[0], ks[1], ks[2]]
    else:
        category, tb = 1, list(ranks)

    padded = list(tb) + [0] * (5 - len(tb))
    score = category
    for value in padded[:5]:
        score = score * 15 + value
    return category, score, tb


def evaluate(cards: list[str]) -> dict:
    """Score 5-7 cards. Returns category, name, score and best 5 cards."""
    if not cards or len(cards) < 5 or len(cards) > 7:
        raise ValueError(f"evaluator expects 5-7 cards, got {len(cards or [])}")
    parsed = [_parse_card(c) for c in cards]
    best = None
    n = len(parsed)
    for a in range(n - 4):
        for b in range(a + 1, n - 3):
            for c in range(b + 1, n - 2):
                for d in range(c + 1, n - 1):
                    for e in range(d + 1, n):
                        combo = [parsed[a], parsed[b], parsed[c], parsed[d],
                                 parsed[e]]
                        category, score, _tb = _score_of_5(combo)
                        if best is None or score > best[1]:
                            best = (category, score, combo)
    category, score, combo = best
    best5 = [RANK_CHARS[c[0] - 2] + c[1] for c in combo]
    return {"category": category, "name": HAND_NAMES[category],
            "score": score, "best5": best5}
