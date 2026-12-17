/* ai.js — poker AI: "tight-aggressive with bluffs" personality. Pure, no DOM.
 * Interface: decide(view) -> {action: 'fold'|'check'|'call'|'raise', amount?}
 *
 * All randomness comes from a seeded RNG passed via createAi({rng}) (a function
 * returning [0,1)); if omitted, one is derived from Date.now(). createAi({seed})
 * is also accepted and derives an rng via PokerDeck.mulberry32.
 *
 * Hand categories (PokerEval): 1 high card, 2 pair, 3 two pair, 4 trips,
 * 5 straight, 6 flush, 7 full house, 8 quads, 9 straight flush.
 *
 * Behavior (see CONFIG below for tunables):
 *   PREFLOP (no board; hole cards judged directly):
 *     strong  (pocket pairs 66+, AK/AQ/AJ, KQ suited) -> raise ~2.5x big blind
 *     medium  (pocket pairs 22-55, AQo/KJo/QJo-ish)   -> call (or check), never raise
 *     weak                                        -> check if free, else fold
 *   POSTFLOP facing no bet (toCall === 0):
 *     full house+ -> slowplays: bets ~half pot with prob slowplayBetChance
 *     pair..flush -> value bet ~half pot (>= big blind, capped at stack)
 *     high card   -> bluffs ~half pot with prob bluffBetChance; never when
 *                    the stack is smaller than the bet size
 *   POSTFLOP facing a bet:
 *     full house+            -> ALWAYS calls (honest monster), at most stack
 *     trips..flush (4-6)     -> calls with prob stubbornCallChance, else folds
 *     give-up rule: bet > giveUpFraction * own stack vs a hand worse than
 *       trips -> always fold, before any bluff rolls
 *     high card / pair / two pair -> bluff-raise with prob bluffRaiseChance,
 *       sized at min(stack, round(stack/3)) and never all-in; if that cap can't
 *       reach a legal (minimum) raise and isn't all-in, fold instead
 *
 * Raise discipline (anti-war, uses the engine's public raise accounting via
 * view.myRaises / view.reRaised; both default to 0/false when absent):
 *   maxRaisesPerRound: never raise once the seat has made this many raises in
 *     the current betting round — call if the price is acceptable, else fold
 *   reRaised: when someone raised after this seat's last action, preflop only
 *     PREMIUM hands (pocket AA/KK, AKs, AQs) keep raising; postflop only two
 *     pair+ may raise (value), never a bluff re-raise
 *   escalation brake: never raise when toCall > escalationBrakeFraction *
 *     own stack, regardless of hand
 *
 * Preflop looseness: a weak preflop hand facing a bet that would otherwise
 * fold calls instead with prob looseCallChance, but only when the price
 * passes both the escalation brake and a <=50%-of-stack preference for
 * folding; postflop weak hands still fold to the give-up rule.
 *
 * Engine note: a 'raise' action's `amount` is the ADDITIONAL chips the acting
 * seat puts in, INCLUDING the call portion (see engine.js validate()); a
 * non-all-in raise must bring the seat's total bet up to at least
 * opponentBet + raiseIncrement (minimum raise; raiseIncrement >= big blind).
 * `view` does not expose the engine's current raise increment, so the AI uses
 * toCall + bigBlind as a conservative minimum-raise proxy.
 */
(function (root, factory) {
  var Eval = (typeof require !== 'undefined') ? require('./evaluator.js') : root.PokerEval;
  var Deck = (typeof require !== 'undefined') ? require('./deck.js') : root.PokerDeck;
  var api = factory(Eval, Deck);
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; }
  if (root) { root.PokerAI = api; }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this), function (Eval, Deck) {
  'use strict';

  // ----- tunables -----
  var CONFIG = {
    // Preflop
    preflopRaiseBBs: 2.5,    // strong hands raise this many big blinds (additional chips incl. call)
    // Postflop, facing no bet
    valueBetFraction: 0.5,   // value / bluff bets sized ~this fraction of the pot
    minBetBBs: 1,            // free-street bets are at least this many big blinds
    slowplayBetChance: 0.4,  // full house+ bets this often when free, else checks
    bluffBetChance: 0.2,     // high-card hands bluff-bet this often when free
    // Postflop, facing a bet
    bluffRaiseChance: 0.15,  // weak/medium hands bluff-raise this often
    bluffCapFraction: 1 / 3, // bluff-raise additional amount capped at round(stack * this)
    stubbornCallChance: 0.3, // trips..flush call this often facing a bet, else fold
    giveUpFraction: 0.5,     // bet > this * own stack vs hand worse than trips: always fold
    // Raise discipline (anti-war)
    maxRaisesPerRound: 3,    // hard ceiling: never raise once this seat has raised this many times in the betting round
    escalationBrakeFraction: 0.4, // never raise when toCall > this * own stack (any hand)
    // Preflop looseness
    looseCallChance: 0.5     // weak preflop hands facing a bet call (instead of folding) this often
  };

  var RANK = { '2': 2, '3': 3, '4': 4, '5': 5, '6': 6, '7': 7, '8': 8, '9': 9, 'T': 10, 'J': 11, 'Q': 12, 'K': 13, 'A': 14 };

  function rankOf(card) { return RANK[card.charAt(0)]; }
  function suitOf(card) { return card.charAt(1); }
  function round10(n) { return Math.round(n / 10) * 10; } // "rounded" = whole $10

  // Preflop hole-card strength: 'strong' | 'medium' | 'weak'.
  function holeStrength(hole) {
    var r1 = rankOf(hole[0]), r2 = rankOf(hole[1]);
    var hi = Math.max(r1, r2), lo = Math.min(r1, r2);
    var suited = suitOf(hole[0]) === suitOf(hole[1]);
    if (r1 === r2) {
      return lo >= 6 ? 'strong' : 'medium'; // pairs 66+ strong, 22-55 medium
    }
    if (hi === 14 && (lo === 13 || lo === 12 || lo === 11)) { return 'strong'; } // AK, AQ, AJ
    if (hi === 13 && lo === 12 && suited) { return 'strong'; }                    // KQ suited
    if (lo >= 10 && suited) { return 'medium'; }                                  // AQo, KJo, QJo, ...
    return 'weak';
  }

  // Premium subset of 'strong': pocket AA/KK, AK suited, AQ suited.
  // These are the only hands allowed to keep raising after being re-raised.
  function isPremium(hole) {
    var r1 = rankOf(hole[0]), r2 = rankOf(hole[1]);
    var hi = Math.max(r1, r2), lo = Math.min(r1, r2);
    if (r1 === r2 && lo >= 13) { return true; }             // AA, KK
    var suited = suitOf(hole[0]) === suitOf(hole[1]);
    if (hi === 14 && suited && (lo === 13 || lo === 12)) { return true; } // AKs, AQs
    return false;
  }

  function createAi(opts) {
    opts = opts || {};
    var bb = opts.bbSize !== undefined ? opts.bbSize : 4; // matches engine default blinds
    var rng = opts.rng || (opts.seed !== undefined ? Deck.mulberry32(opts.seed)
      : Deck.mulberry32((Date.now() ^ 0x9E3779B9) >>> 0));

    return {
      decide: function (view) {
        // view: { hole:[], board:[], toCall, stack, pot, actor }
        if (view.actor === null || view.actor === undefined) {
          return { action: 'check' }; // defensive; should not be asked off-turn
        }
        if (!view.hole || view.hole.length !== 2) {
          return { action: 'fold' }; // defensive; never decide without hole cards
        }
        var stack = view.stack, toCall = view.toCall;
        // Minimum additional amount for a legal non-all-in raise (proxy: the
        // engine's raise increment is at least the big blind, and raising by
        // ~2x the call keeps the new total above oppBet + increment in the
        // common chains; the view does not expose the engine's raise increment).
        var minRaiseAdd = Math.max(2 * toCall, bb);

        // ----- raise discipline (see CONFIG) -----
        // myRaises: raises THIS seat made in the current betting round;
        // reRaised: someone raised after this seat's last action this round.
        // Both come from the engine's public accounting; default to the old
        // always-may-raise behavior when a view lacks them.
        var myRaises = view.myRaises || 0;
        var reRaised = !!view.reRaised;
        var atRaiseCap = myRaises >= CONFIG.maxRaisesPerRound;
        var escalated = toCall > CONFIG.escalationBrakeFraction * stack;
        var mayRaise = !atRaiseCap && !escalated;

        // ----- PREFLOP: no board yet; judge the hole cards directly -----
        if (view.board.length === 0) {
          var strength = holeStrength(view.hole);
          if (strength === 'strong') {
            // re-raise discipline: after being raised, only premium holdings
            // (AA/KK, AKs, AQs) keep raising; medium/strong others play on
            if (mayRaise && (!reRaised || isPremium(view.hole))) {
              if (stack <= toCall) {
                // not enough left to raise: get it in / check
                return toCall > 0 ? { action: 'call', amount: Math.min(toCall, stack) } : { action: 'check' };
              }
              var target = round10(Math.max(CONFIG.preflopRaiseBBs * bb, minRaiseAdd));
              return { action: 'raise', amount: Math.min(Math.max(target, minRaiseAdd), stack) }; // all-in if stack is short
            }
            // raise blocked (cap / brake / re-raised with a non-premium hand):
            // call if the price is acceptable (within the escalation brake),
            // otherwise fold
            if (toCall === 0) { return { action: 'check' }; }
            if (escalated) { return { action: 'fold' }; }
            return { action: 'call', amount: Math.min(toCall, stack) };
          }
          if (strength === 'medium') {
            // call or check; never raise
            return toCall > 0 ? { action: 'call', amount: Math.min(toCall, stack) } : { action: 'check' };
          }
          // weak: check if free; facing a bet, occasionally call loose
          // (preflop only — postflop weak hands still follow give-up/fold).
          // Only when the call passes the escalation brake and stays within
          // the <=50%-of-stack preference (a loose all-in call with a junk
          // hand is acceptable, but prefer folding beyond that).
          if (toCall > 0) {
            if (!escalated && toCall <= 0.5 * stack && rng() < CONFIG.looseCallChance) {
              return { action: 'call', amount: Math.min(toCall, stack) };
            }
            return { action: 'fold' };
          }
          return { action: 'check' };
        }

        // ----- POSTFLOP -----
        var cat = Eval.evaluate(view.hole.concat(view.board)).category;

        // honest monster: full house+ ALWAYS calls facing a bet; slowplays when free
        if (cat >= 7) {
          if (toCall > 0) {
            return { action: 'call', amount: Math.min(toCall, stack) };
          }
          if (stack > 0 && mayRaise && rng() < CONFIG.slowplayBetChance) {
            var slowBet = Math.max(round10(view.pot * CONFIG.valueBetFraction), CONFIG.minBetBBs * bb);
            return { action: 'raise', amount: Math.min(slowBet, stack) };
          }
          return { action: 'check' };
        }

        if (toCall === 0) {
          if (stack <= 0 || !mayRaise) { return { action: 'check' }; } // raise cap / brake: check instead
          var halfPot = Math.max(round10(view.pot * CONFIG.valueBetFraction), CONFIG.minBetBBs * bb);
          if (cat >= 2) {
            // pair or better: value bet ~half pot (>= big blind, capped at stack)
            return { action: 'raise', amount: Math.min(halfPot, stack) };
          }
          // high card: bluff ~half pot; never bluff when stack < bet size
          if (stack >= halfPot && rng() < CONFIG.bluffBetChance) {
            return { action: 'raise', amount: halfPot };
          }
          return { action: 'check' };
        }

        // facing a bet:
        // give-up rule: a bet bigger than giveUpFraction * own stack vs a hand
        // worse than trips is always folded, regardless of bluff rolls.
        if (cat < 4 && toCall > CONFIG.giveUpFraction * stack) {
          return { action: 'fold' };
        }
        if (cat >= 4) {
          // trips..flush: stubborn call, else fold (cat 7+ handled above)
          return rng() < CONFIG.stubbornCallChance
            ? { action: 'call', amount: Math.min(toCall, stack) }
            : { action: 'fold' };
        }
        // weak/medium (high card, pair, two pair): bluff-raise or fold.
        // Re-raise discipline: after being re-raised, only two pair+ may keep
        // raising (value), never a bluff re-raise with weaker holdings.
        if (stack <= toCall) { return { action: 'fold' }; } // stack only covers the call; can't raise
        if (mayRaise && (!reRaised || cat >= 3) && rng() < CONFIG.bluffRaiseChance) {
          var cap = Math.min(stack, round10(stack * CONFIG.bluffCapFraction));
          // must be a legal raise (>= min-raise proxy) and never an all-in bluff
          if (cap >= minRaiseAdd && cap < stack) {
            return { action: 'raise', amount: cap };
          }
          // cap can't reach the legal minimum without going all-in: fold instead
        }
        return { action: 'fold' };
      }
    };
  }

  return { createAi: createAi, CONFIG: CONFIG };
});