/* deck.js — deck creation + seedable shuffle. Pure, no DOM. */
(function (root, factory) {
  var api = factory();
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; }
  if (root) { root.PokerDeck = api; }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this), function () {
  'use strict';

  var RANK_CHARS = '23456789TJQKA';
  var SUITS = ['s', 'h', 'd', 'c'];

  // Seedable 32-bit PRNG (mulberry32). Same seed => same sequence.
  function mulberry32(seed) {
    var a = seed >>> 0;
    return function () {
      a |= 0; a = (a + 0x6D2B79F5) | 0;
      var t = Math.imul(a ^ (a >>> 15), 1 | a);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  // Standard 52-card deck, cards as strings like "As", "Td", "9h", "Kc".
  function makeDeck() {
    var deck = [];
    for (var s = 0; s < SUITS.length; s++) {
      for (var r = 0; r < RANK_CHARS.length; r++) {
        deck.push(RANK_CHARS[r] + SUITS[s]);
      }
    }
    return deck;
  }

  // Fisher-Yates shuffle using the supplied rng. Returns the same (mutated) array.
  function shuffle(deck, rng) {
    for (var i = deck.length - 1; i > 0; i--) {
      var j = Math.floor(rng() * (i + 1));
      var tmp = deck[i]; deck[i] = deck[j]; deck[j] = tmp;
    }
    return deck;
  }

  return {
    RANK_CHARS: RANK_CHARS,
    mulberry32: mulberry32,
    makeDeck: makeDeck,
    shuffle: shuffle
  };
});