/* evaluator.js — pure 5-7 card Texas hold'em hand evaluator. No DOM access.
 * evaluate(cards) -> { category, name, score, tiebreak, best5 }
 * category: 1 high card, 2 pair, 3 two pair, 4 trips, 5 straight, 6 flush,
 *           7 full house, 8 quads, 9 straight flush.
 * score: a single number; higher always beats lower.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; }
  if (root) { root.PokerEval = api; }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this), function () {
  'use strict';

  var RANK_CHARS = '23456789TJQKA';
  var NAMES = ['', 'High Card', 'Pair', 'Two Pair', 'Three of a Kind', 'Straight',
    'Flush', 'Full House', 'Four of a Kind', 'Straight Flush'];

  function parseCard(c) {
    if (typeof c === 'string') {
      var rank = RANK_CHARS.indexOf(c[0].toUpperCase()) + 2; // 2..14
      if (rank < 2) { throw new Error('bad card: ' + c); }
      return { rank: rank, suit: c[1].toLowerCase() };
    }
    return { rank: c.rank, suit: c.suit };
  }

  function scoreOf5(cards5) {
    var ranks = cards5.map(function (c) { return c.rank; }).sort(function (a, b) { return b - a; });
    var isFlush = cards5.every(function (c) { return c.suit === cards5[0].suit; });

    // straight detection
    var unique = ranks.filter(function (r, i) { return ranks.indexOf(r) === i; });
    var straightHigh = 0;
    if (unique.length === 5) {
      var consec = true;
      for (var i = 1; i < 5; i++) { if (unique[i - 1] - unique[i] !== 1) { consec = false; break; } }
      if (consec) { straightHigh = unique[0]; }
      else if (unique[0] === 14 && unique[1] === 5 && unique[4] === 2) { straightHigh = 5; } // wheel A-2-3-4-5
    }

    // rank counts -> groups sorted by count desc, then rank desc
    var counts = {};
    ranks.forEach(function (r) { counts[r] = (counts[r] || 0) + 1; });
    var groups = Object.keys(counts).map(function (r) { return { rank: +r, count: counts[r] }; })
      .sort(function (a, b) { return b.count - a.count || b.rank - a.rank; });

    var category, tb;
    if (straightHigh && isFlush) { category = 9; tb = [straightHigh]; }
    else if (groups[0].count === 4) {
      category = 8;
      var quadKick = ranks.filter(function (r) { return r !== groups[0].rank; })[0];
      tb = [groups[0].rank, quadKick];
    }
    else if (groups[0].count === 3 && groups[1].count === 2) { category = 7; tb = [groups[0].rank, groups[1].rank]; }
    else if (isFlush) { category = 6; tb = ranks.slice(); }
    else if (straightHigh) { category = 5; tb = [straightHigh]; }
    else if (groups[0].count === 3) {
      category = 4;
      var kick = ranks.filter(function (r) { return r !== groups[0].rank; }).sort(function (a, b) { return b - a; });
      tb = [groups[0].rank, kick[0], kick[1]];
    }
    else if (groups[0].count === 2 && groups[1].count === 2) {
      category = 3;
      var kicker = ranks.filter(function (r) { return r !== groups[0].rank && r !== groups[1].rank; })[0];
      tb = [groups[0].rank, groups[1].rank, kicker];
    }
    else if (groups[0].count === 2) {
      category = 2;
      var ks = ranks.filter(function (r) { return r !== groups[0].rank; }).sort(function (a, b) { return b - a; });
      tb = [groups[0].rank, ks[0], ks[1], ks[2]];
    }
    else { category = 1; tb = ranks.slice(); }

    // comparable score: base-15 over category + 5 tiebreak slots
    var score = 0;
    var padded = tb.slice();
    while (padded.length < 5) { padded.push(0); }
    score = category;
    for (var k = 0; k < 5; k++) { score = score * 15 + padded[k]; }
    return { category: category, score: score, tiebreak: tb };
  }

  function combinations(arr, k) {
    var out = [];
    function rec(start, combo) {
      if (combo.length === k) { out.push(combo.slice()); return; }
      for (var i = start; i < arr.length; i++) {
        combo.push(arr[i]);
        rec(i + 1, combo);
        combo.pop();
      }
    }
    rec(0, []);
    return out;
  }

  function evaluate(cards) {
    if (!cards || cards.length < 5 || cards.length > 7) {
      throw new Error('evaluator expects 5-7 cards, got ' + (cards ? cards.length : 0));
    }
    var parsed = cards.map(parseCard);
    var best = null;
    var combos = combinations(parsed, 5);
    for (var i = 0; i < combos.length; i++) {
      var s = scoreOf5(combos[i]);
      if (!best || s.score > best.score) {
        best = s;
        best.best5 = combos[i].map(function (c) {
          return RANK_CHARS[c.rank - 2] + c.suit;
        });
      }
    }
    return {
      category: best.category,
      name: NAMES[best.category],
      score: best.score,
      tiebreak: best.tiebreak,
      best5: best.best5
    };
  }

  return { evaluate: evaluate, NAMES: NAMES };
});