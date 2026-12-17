/* engine.js — pure no-limit hold'em state machine, heads-up or multiway.
 * No DOM access.
 *
 * Seats: 0..N-1 (createGame({numSeats}), default 2 for backwards compat).
 * Seat 0 is the human; the rest are AI. Button rotates each hand to the next
 * seat still holding chips. Button posts SB, next live seat posts BB.
 * Heads-up (2 seats) reproduces classic heads-up: button = SB, acts first
 * preflop, last postflop. Blinds default $2/$4, stacks default $10,000.
 *
 * Actions: game.act(seat, {action: 'fold'|'check'|'call'|'raise', amount?})
 *   - raise `amount` is ADDITIONAL chips the seat puts in (includes the call part).
 *   - Any all-in is allowed; non-all-in raises must be >= highestBet + current
 *     raise increment (min-raise = big blind until increased).
 *
 * Betting rounds end when every active player has acted AND bets are level;
 * all-in players don't act again and don't block completion.
 *
 * Pots: built from per-player totals with side pots for deeper stacks; each
 * pot is awarded to the best hand among non-folded eligible contributors,
 * split ties within a pot; uncalled excess is refunded to the over-contributor.
 * Fold-win pays the whole pot to the last standing player.
 *
 * Game over (exactly two conditions):
 *   (a) seat 0 (the human) at $0 -> game over, human loses;
 *   (b) all AI seats at $0 -> game over, human wins.
 * If only SOME AI seats bust, the game continues short-handed.
 *
 * State fields (state = game.state):
 *   seats[i]: {name, stack, hole[], bet, total, folded, acted, allIn, out}
 *   board[], pot (collected), street, actor (seat or null), button, sbSeat,
 *   bbSeat (seats posting the blinds this hand; null outside a hand),
 *   handNumber,
 *   log[], gameOver, lastResult, raiseInc, numSeats,
 *   raisesThisRound (raise actions taken in the current betting round),
 *   actionSeq / lastRaiseSeq (raise sequencing for aiView's reRaised flag),
 *   activeSeats (live seats), remainingAi (AI seats still holding chips)
 *   seats[i] also carries raisesThisRound / lastActionSeq (per-seat, same round)
 *
 * aiView(seat) exposes only that seat's own hole + public info; since the
 * raise-accounting addition it also exposes myRaises (raises THIS seat has
 * made in the current betting round) and reRaised (a raise occurred after
 * this seat's last action this round) — both public information.
 */
(function (root, factory) {
  var Deck = (typeof require !== 'undefined') ? require('./deck.js') : root.PokerDeck;
  var Eval = (typeof require !== 'undefined') ? require('./evaluator.js') : root.PokerEval;
  var api = factory(Deck, Eval);
  if (typeof module !== 'undefined' && module.exports) { module.exports = api; }
  if (root) { root.PokerEngine = api; }
})(typeof window !== 'undefined' ? window : (typeof globalThis !== 'undefined' ? globalThis : this), function (Deck, Eval) {
  'use strict';

  function createGame(opts) {
    opts = opts || {};
    var numSeats = opts.numSeats !== undefined ? opts.numSeats : 2;
    var rng = opts.rng || (opts.seed !== undefined ? Deck.mulberry32(opts.seed) : Math.random);
    var game = {
      rng: rng,
      sbSize: opts.sbSize !== undefined ? opts.sbSize : 2,
      bbSize: opts.bbSize !== undefined ? opts.bbSize : 4,
      startStack: opts.stackSize !== undefined ? opts.stackSize : 10000,
      state: null
    };

    var seats = [];
    for (var i = 0; i < numSeats; i++) {
      seats.push({
        name: (opts.names && opts.names[i]) || (i === 0 ? 'You' : 'AI'),
        stack: game.startStack, hole: [], bet: 0, total: 0,
        folded: false, acted: false, allIn: false, out: false,
        raisesThisRound: 0, lastActionSeq: 0
      });
    }
    game.state = {
      seats: seats,
      deck: [], deckPos: 0,
      sbSize: game.sbSize,
      bbSize: game.bbSize,
      board: [],
      pot: 0,
      street: 'idle',
      actor: null,
      button: 0,
      sbSeat: null,
      bbSeat: null,
      raiseInc: 0,
      raisesThisRound: 0,
      actionSeq: 0,
      lastRaiseSeq: 0,
      handNumber: 0,
      log: [],
      gameOver: false,
      lastResult: null,
      numSeats: numSeats,
      activeSeats: [],
      remainingAi: 0
    };

    function log(text) {
      game.state.log.push('Hand #' + game.state.handNumber + ': ' + text);
      if (game.state.log.length > 500) { game.state.log.splice(0, game.state.log.length - 500); }
    }

    function isLive(s) { return !s.out && s.stack > 0; } // still holding chips

    function refreshActive() {
      var st = game.state;
      st.activeSeats = [];
      var ai = 0;
      for (var i = 0; i < st.seats.length; i++) {
        var s = st.seats[i];
        s.out = s.stack <= 0;
        if (!s.out) {
          st.activeSeats.push(i);
          if (i > 0) { ai++; }
        }
      }
      st.remainingAi = ai;
    }

    function liveSeats() {
      var out = [];
      for (var i = 0; i < game.state.seats.length; i++) { if (isLive(game.state.seats[i])) { out.push(i); } }
      return out;
    }

    function nextSeat(from) {
      var n = game.state.seats.length;
      for (var k = 1; k <= n; k++) {
        var i = (from + k) % n;
        if (isLive(game.state.seats[i])) { return i; }
      }
      return from;
    }

    function prevLiveSeat(from) {
      var n = game.state.seats.length;
      for (var k = 1; k <= n; k++) {
        var i = (from + n - k) % n;
        if (isLive(game.state.seats[i])) { return i; }
      }
      return from;
    }

    // seats still in the current hand (not busted, not folded this hand)
    function handPlayers() {
      var out = [];
      var st = game.state;
      for (var i = 0; i < st.seats.length; i++) {
        var s = st.seats[i];
        if (!s.out && !s.folded) { out.push(i); }
      }
      return out;
    }

    // seats in the hand who could still act (not folded, not all-in)
    function actorsInHand() {
      var out = [];
      handPlayers().forEach(function (i) { if (!game.state.seats[i].allIn) { out.push(i); } });
      return out;
    }

    function canBetStreet() { return actorsInHand().length >= 2; }

    function highestBet() {
      var h = 0;
      game.state.seats.forEach(function (s) { if (s.bet > h) { h = s.bet; } });
      return h;
    }

    function totalBets() {
      var t = 0;
      game.state.seats.forEach(function (s) { t += s.bet; });
      return t;
    }

    function draw() { return game.state.deck[game.state.deckPos++]; }

    function toCall(seat) {
      var s = game.state.seats[seat];
      return Math.max(0, highestBet() - s.bet);
    }

    function minRaiseTotal(seat) {
      // smallest legal total bet for a non-all-in raise
      var s = game.state.seats[seat];
      return highestBet() + game.state.raiseInc;
    }

    function legalActions(seat) {
      var st = game.state;
      var s = st.seats[seat];
      if (!s) { return { canAct: false }; }
      var tc = toCall(seat);
      var canAct = st.actor === seat && !st.gameOver &&
        st.street !== 'showdown' && !s.folded && !s.out;
      var callAmt = Math.min(tc, s.stack);
      var out = {
        canAct: canAct,
        fold: canAct,
        check: canAct && tc === 0,
        call: canAct && tc > 0,
        callAmount: callAmt,
        canRaise: canAct && s.stack > tc, // need chips beyond the call to raise
        minRaiseAdditional: canAct && s.stack > tc ? game.state.raiseInc : 0,
        maxRaiseAdditional: canAct ? s.stack : 0
      };
      // minimum additional amount for a non-all-in raise:
      if (out.canRaise) {
        var minAdd = minRaiseTotal(seat) - s.bet;
        out.minRaiseAdditional = Math.min(minAdd, s.stack); // if stack can't reach it, only all-in is legal
      }
      return out;
    }

    function validate(seat, action) {
      var st = game.state;
      var s = st.seats[seat];
      if (!s) { return 'No such seat.'; }
      if (st.gameOver) { return 'Game is over — start a new game.'; }
      if (st.street === 'showdown' || st.street === 'idle') { return 'No hand in progress.'; }
      if (st.actor !== seat) { return 'Not your turn.'; }
      if (s.folded) { return 'You have folded.'; }
      var tc = toCall(seat);
      if (action.action === 'fold') { return null; }
      if (action.action === 'check') {
        if (tc !== 0) { return 'You must call ' + tc + ' or fold.'; }
        return null;
      }
      if (action.action === 'call') { return null; }
      if (action.action === 'raise') {
        var amount = action.amount;
        if (typeof amount !== 'number' || amount <= 0 || amount > s.stack) { return 'Invalid raise amount.'; }
        if (s.stack <= tc) { return 'You cannot raise — your remaining stack only covers the call.'; }
        var newBet = s.bet + amount;
        var isAllIn = amount === s.stack;
        if (!isAllIn && newBet < minRaiseTotal(seat)) {
          return 'Raise too small: minimum bet is ' + minRaiseTotal(seat) + '.';
        }
        return null;
      }
      return 'Unknown action: ' + action.action;
    }

    function payChips(s, n) {
      n = Math.min(n, s.stack);
      s.stack -= n;
      s.bet += n;
      s.total += n;
      return n;
    }

    // acting-seat state for the current action: afterAction() scans for the
    // next seat to act starting just after this seat (per-action, so the
    // multiway ordering is correct with N seats).
    var lastSeat = 0;

    function applyAction(seat, action) {
      var err = validate(seat, action);
      if (err) { return { ok: false, error: err }; }
      lastSeat = seat;
      var st = game.state;
      var s = st.seats[seat];
      var tc = toCall(seat);

      // raise accounting: sequence every action so aiView can answer "was I
      // re-raised?" (lastRaiseSeq vs this seat's lastActionSeq)
      st.actionSeq += 1;
      s.lastActionSeq = st.actionSeq;

      if (action.action === 'fold') {
        s.folded = true;
        s.acted = true;
        log(s.name + ' folds.');
        var standing = handPlayers();
        if (standing.length <= 1) {
          endHandByFold(standing[0], seat); // seat = the player who just folded
        } else {
          lastSeat = seat;
          afterAction(); // may run out the board if <2 can bet
        }
        return { ok: true };
      }
      if (action.action === 'check') {
        s.acted = true;
        log(s.name + ' checks.');
      } else if (action.action === 'call') {
        var paid = payChips(s, tc);
        s.acted = true;
        if (s.stack === 0 && tc > 0) { s.allIn = true; }
        log(s.name + (s.stack === 0 ? ' calls all-in for ' + paid + '.' : ' calls ' + paid + '.'));
      } else if (action.action === 'raise') {
        var add = Math.min(action.amount, s.stack);
        var oldBet = s.bet;
        var beforeHigh = highestBet();
        payChips(s, add);
        s.acted = true;
        var newBet = s.bet;
        if (newBet > beforeHigh) { // a raise (not an all-in undercall) resets the increment
          var inc = newBet - beforeHigh;
          if (inc > st.raiseInc) { st.raiseInc = inc; }
          // everyone still to act in the hand must act again on a real raise
          if (newBet > beforeHigh) {
            st.raisesThisRound += 1;
            s.raisesThisRound += 1;
            st.lastRaiseSeq = st.actionSeq;
            handPlayers().forEach(function (i) {
              var p = st.seats[i];
              if (!p.allIn && i !== seat) { p.acted = false; }
            });
          }
        }
        if (s.stack === 0) {
          s.allIn = true;
          log(s.name + ' goes all-in to ' + newBet + '.');
        } else {
          log(s.name + (oldBet === 0 ? ' bets ' : ' raises to ') + newBet + '.');
        }
      }
      st.actor = null;
      return afterAction();
    }

    // next seat in the hand allowed to act, scanning clockwise starting just
    // after `after` (wrapping to `after + 1`); undefined when nobody may act
    function nextToAct(after) {
      var st = game.state;
      var n = st.seats.length;
      for (var k = 1; k <= n; k++) {
        var i = (after + k) % n;
        var s = st.seats[i];
        if (s.out || s.folded || s.allIn || s.acted) { continue; }
        return i;
      }
      return undefined;
    }

    function afterAction() {
      var st = game.state;
      // round ends when every non-all-in hand player has acted and bets are level
      var actors = actorsInHand();
      var allActed = actors.length === 0 || actors.every(function (i) { return st.seats[i].acted; });
      // all-in bets above the contenders' level are uncalled/unmatchable and
      // never block completion — once everyone who can act has acted, the
      // round is over (any money above the matched level is refunded later)
      if (handPlayers().length <= 1 || allActed) {
        endBettingRound();
      } else {
        st.actor = nextToAct(lastSeat);
        if (st.actor === undefined) { endBettingRound(); }
      }
      return { ok: true };
    }

    function collectBets() {
      var st = game.state;
      st.pot += totalBets();
      st.seats.forEach(function (s) { s.bet = 0; });
    }

    function endBettingRound() {
      var st = game.state;
      collectBets();
      st.seats.forEach(function (s) { s.acted = false; s.raisesThisRound = 0; s.lastActionSeq = 0; });
      st.raiseInc = st.bbSize;
      st.raisesThisRound = 0;
      st.actionSeq = 0;
      st.lastRaiseSeq = 0;
      st.actor = null;

      if (st.street === 'preflop') {
        st.street = 'flop';
        st.board.push(draw(), draw(), draw());
        log('Flop: ' + st.board.join(' '));
        finishStreetOrRunout();
      } else if (st.street === 'flop') {
        st.street = 'turn';
        st.board.push(draw());
        log('Turn: ' + st.board.join(' '));
        finishStreetOrRunout();
      } else if (st.street === 'turn') {
        st.street = 'river';
        st.board.push(draw());
        log('River: ' + st.board.join(' '));
        finishStreetOrRunout();
      } else {
        showdown();
      }
    }

    // first ACTIVE seat left of the button acts on later streets
    function firstActiveLeftOfButton() {
      var st = game.state;
      for (var k = 1; k <= st.seats.length; k++) {
        var i = (st.button + k) % st.seats.length;
        var s = st.seats[i];
        if (!s.out && !s.folded && !s.allIn) { return i; }
      }
      return undefined;
    }

    function finishStreetOrRunout() {
      var st = game.state;
      var first = firstActiveLeftOfButton();
      if (canBetStreet() && first !== undefined) {
        st.actor = first;
      } else {
        st.actor = null;
        // deal remaining streets automatically
        var guard = 0;
        while (st.street !== 'river' && st.street !== 'showdown' && guard++ < 3) {
          if (st.street === 'flop') {
            st.street = 'turn'; st.board.push(draw()); log('Turn: ' + st.board.join(' '));
          } else if (st.street === 'turn') {
            st.street = 'river'; st.board.push(draw()); log('River: ' + st.board.join(' '));
          }
        }
        if (st.street === 'river') { showdown(); }
      }
    }

    // ----- pots -----
    // Build side pots from per-player totals. Each layer's contributors are
    // every seat that put in at least that much (including folded seats —
    // their money stays in the pot); eligibility to WIN is decided at award
    // time by excluding folded players (their layer contribution refunds to
    // the pot and is re-awarded among the non-folded).
    function buildPots() {
      var st = game.state;
      var players = [];
      st.seats.forEach(function (s, i) { if (s.total > 0) { players.push({ seat: i, total: s.total }); } });
      var pots = [];
      var guard = 0;
      while (players.length > 0 && guard++ < 32) {
        var minTotal = Infinity;
        players.forEach(function (p) { if (p.total < minTotal) { minTotal = p.total; } });
        if (minTotal <= 0) {
          players.forEach(function (p) { st.seats[p.seat].stack += p.total; });
          players = [];
          break;
        }
        // this layer's contributors: every seat that put in at least minTotal
        var contributors = [];
        players.forEach(function (p) { contributors.push(p.seat); });
        var amount = 0;
        players.forEach(function (p) { amount += minTotal; p.total -= minTotal; });
        pots.push({ amount: amount, contributors: contributors });
        players = players.filter(function (p) { return p.total > 0; });
      }
      return pots;
    }

    function awardPot(amount, eligible) {
      var st = game.state;
      if (amount <= 0 || eligible.length === 0) { return null; }
      if (eligible.length === 1) {
        st.seats[eligible[0]].stack += amount;
        return { amount: amount, winner: [eligible[0]], split: false, scores: null };
      }
      var best = -1;
      eligible.forEach(function (i) {
        var sc = Eval.evaluate(st.seats[i].hole.concat(st.board)).score;
        if (sc > best) { best = sc; }
      });
      var winners = eligible.filter(function (i) {
        return Eval.evaluate(st.seats[i].hole.concat(st.board)).score === best;
      });
      var share = Math.floor(amount / winners.length);
      var rem = amount - share * winners.length;
      // odd chips go to the first winner(s) left of the button (seat order)
      var order = winners.slice().sort(function (a, b) {
        var da = (a - st.button + st.seats.length) % st.seats.length;
        var db = (b - st.button + st.seats.length) % st.seats.length;
        return da - db;
      });
      order.forEach(function (w, idx) {
        st.seats[w].stack += share + (idx < rem ? 1 : 0);
      });
      return { amount: amount, winner: winners, split: winners.length > 1, scores: best };
    }

    function showdown() {
      var st = game.state;
      st.street = 'showdown';
      st.actor = null;
      st.sbSeat = null;
      st.bbSeat = null;

      var inHand = [];
      st.seats.forEach(function (s, i) {
        if (!s.out && !s.folded && s.hole && s.hole.length === 2) { inHand.push(i); }
      });
      var hands = {};
      inHand.forEach(function (i) {
        hands[i] = Eval.evaluate(st.seats[i].hole.concat(st.board));
      });
      inHand.forEach(function (i) {
        log('Showdown: ' + st.seats[i].name + ' has ' + hands[i].name +
          ' (' + hands[i].best5.join(' ') + ').');
      });

      var pots = buildPots();
      var awards = [];
      pots.forEach(function (p) {
        // folded players' layer contributions stay in the pot but cannot be
        // won; eligibility excludes them
        var eligible = p.contributors.filter(function (i) {
          return !st.seats[i].folded && !st.seats[i].out && hands[i];
        });
        if (eligible.length === 0) {
          if (inHand.length === 1) {
            // everyone else folded: the last standing player takes this layer
            // too (fold-win pays the whole pot)
            awardPot(p.amount, inHand);
            return;
          }
          // layer nobody in the hand can win (uncalled excess above a short
          // all-in, contenders folded): refund to the deepest contributor; if
          // that is a folded contributor it is simply their own money back
          var deepest = st.seats.map(function (s, i2) { return { i: i2, t: s.total }; })
            .sort(function (a, b) { return b.t - a.t; })[0].i;
          st.seats[deepest].stack += p.amount;
          awards.push({ amount: p.amount, winners: [deepest], split: false, refund: true });
          log('Uncalled ' + p.amount + ' returned to ' + st.seats[deepest].name + '.');
          return;
        }
        var aw = awardPot(p.amount, eligible);
        if (aw) {
          awards.push({ amount: p.amount, winners: aw.winner, split: aw.split });
          var names = aw.winner.map(function (w) { return st.seats[w].name; }).join(' & ');
          if (pots.length > 1 || aw.winner.length > 1) {
            log(names + ' ' + (aw.winner.length > 1 ? 'split' : 'wins') + ' pot of ' + p.amount + '.');
          } else {
            log(names + ' wins pot of ' + p.amount + '.');
          }
        }
      });
      // st.pot's money is fully covered by the per-seat totals awarded above
      // (bets were collected via collectBets); just clear the running total.
      st.pot = 0;

      var winnerList = [];
      awards.forEach(function (a) { a.winners.forEach(function (w) { if (winnerList.indexOf(w) === -1) { winnerList.push(w); } }); });

      st.lastResult = {
        winners: winnerList,
        amount: awards.reduce(function (t, a) { return t + a.amount; }, 0),
        split: awards.some(function (a) { return a.split; }),
        folded: false,
        hands: hands,
        pots: awards
      };
      // Heads-up compat fields (existing tests read .winner)
      st.lastResult.winner = winnerList.length === 1 ? winnerList[0] : -1;
      endHandCheck();
    }

    // folderSeat is optional: the seat that folded last, supplied by the fold
    // action so the UI can answer "would I have won had they not folded?".
    // Without it (or when the winner is not the human), behavior is exactly
    // as before: no reveal, identical payout.
    function endHandByFold(winner, folderSeat) {
      var st = game.state;
      var pool = st.pot + totalBets();
      st.seats[winner].stack += pool;
      st.pot = 0;
      st.seats.forEach(function (s) { s.bet = 0; });
      st.street = 'showdown';
      st.actor = null;
      st.sbSeat = null;
      st.bbSeat = null;
      st.lastResult = {
        winner: winner, winners: [winner], amount: pool, split: false,
        folded: true, hands: null, pots: [{ amount: pool, winners: [winner] }]
      };
      // Counterfactual reveal: ONLY when the human (seat 0) takes the pot
      // uncontested AND we know which seat folded last. Display/state only —
      // the payout above is never touched. Eval needs 5-7 cards, so a
      // preflop fold-win (empty board) gets no reveal. Uses the injected
      // Eval exactly like showdown() does (never `root.` inside the factory).
      if (winner === 0 && folderSeat !== undefined && folderSeat !== null &&
          folderSeat !== 0 && st.board.length >= 3 &&
          st.seats[0].hole.length === 2 &&
          st.seats[folderSeat].hole && st.seats[folderSeat].hole.length === 2) {
        var wHand = Eval.evaluate(st.seats[0].hole.concat(st.board));
        var lHand = Eval.evaluate(st.seats[folderSeat].hole.concat(st.board));
        st.lastResult.reveal = {
          winnerSeat: 0,
          loserSeat: folderSeat,
          winnerHand: { name: wHand.name, best5: wHand.best5 },
          loserHand: { name: lHand.name, best5: lHand.best5 },
          winnerWouldWin: wHand.score > lHand.score,
          tie: wHand.score === lHand.score
        };
      }
      log(st.seats[winner].name + ' wins ' + pool + ' (uncontested).');
      endHandCheck();
    }

    function endHandCheck() {
      var st = game.state;
      refreshActive();
      var humanOut = st.seats[0].stack <= 0;
      var allAiOut = true;
      for (var i = 1; i < st.seats.length; i++) {
        if (st.seats[i].stack > 0) { allAiOut = false; break; }
      }
      if (humanOut || allAiOut) {
        st.gameOver = true;
        if (humanOut) {
          st.gameOverWinner = -1; // the human lost
          log('Game over — you are out of chips. The AIs win the match.');
        } else {
          st.gameOverWinner = 0; // the human won
          log('Game over — every AI is out. You win the match!');
        }
      } else if (st.seats.length > 2) {
        log('Short-handed: ' + st.activeSeats.length + ' players remain' +
          (st.remainingAi === 1 ? ' (heads-up next).' : '.'));
      }
    }

    function newHand() {
      var st = game.state;
      if (st.gameOver) { return false; }
      refreshActive();
      var live = liveSeats();
      if (live.length < 2) { return false; }
      st.handNumber += 1;
      if (st.handNumber > 1) { st.button = nextSeat(st.button); } // rotate to the next live seat
      st.board = [];
      st.pot = 0;
      st.street = 'preflop';
      st.raiseInc = st.bbSize;
      st.raisesThisRound = 0;
      st.actionSeq = 0;
      st.lastRaiseSeq = 0;
      st.lastResult = null;
      st.seats.forEach(function (s) {
        s.bet = 0; s.total = 0; s.folded = false; s.acted = false; s.hole = [];
        s.allIn = false; s.raisesThisRound = 0; s.lastActionSeq = 0;
      });
      st.deck = Deck.shuffle(Deck.makeDeck(), game.rng);
      st.deckPos = 0;
      live.forEach(function (i) {
        st.seats[i].hole.push(draw());
        st.seats[i].hole.push(draw());
      });
      // Button posts the small blind; the next live seat posts the big blind.
      var sb = st.button, bb = nextSeat(st.button);
      st.sbSeat = sb; // state exposure for the UI (static SB/BB tags)
      st.bbSeat = bb;
      postBlind(sb, st.sbSize, 'small blind');
      postBlind(bb, st.bbSize, 'big blind');
      log(st.seats[sb].name + ' is on the button (SB).');
      var utg = nextSeat(bb);
      if (utg === sb || st.seats.length === 2) {
        // heads-up (only two live seats): the button posts SB and acts first
        st.actor = sb;
        lastSeat = sb;
      } else if (canBetStreet()) {
        // preflop action starts left of the BB (UTG)
        st.actor = utg;
      } else {
        // nobody left to act preflop (all-in from the blinds): run the board out
        st.actor = null;
        endBettingRound();
        return true;
      }
      return true;
    }

    function postBlind(seat, size, label) {
      var s = game.state.seats[seat];
      if (s.stack <= 0) { s.folded = false; return; }
      var paid = payChips(s, size);
      log(s.name + ' posts ' + label + ' of ' + paid + '.');
      if (s.stack === 0) { s.allIn = true; log(s.name + ' is all-in.'); }
    }

    function newGame() {
      var st = game.state;
      st.seats.forEach(function (s) { s.stack = game.startStack; });
      st.gameOver = false;
      st.gameOverWinner = undefined;
      st.lastResult = null;
      st.log = [];
      st.handNumber = 0;
      refreshActive();
      // button keeps rotating normally across games
      newHand();
    }

    // View for an AI opponent: only that seat's hole cards + public board.
    function aiView(seat) {
      var st = game.state;
      var s = st.seats[seat];
      return {
        hole: s.hole.slice(),
        board: st.board.slice(),
        toCall: toCall(seat),
        stack: s.stack,
        pot: st.pot + totalBets(),
        actor: st.actor,
        // public raise accounting for the AI's raise discipline: raises THIS
        // seat made in the current betting round, and whether a raise happened
        // after this seat's last action this round (sequencing is public info)
        myRaises: s.raisesThisRound,
        reRaised: s.lastActionSeq > 0 && st.lastRaiseSeq > s.lastActionSeq
      };
    }

    game.act = applyAction;
    game.newHand = newHand;
    game.newGame = newGame;
    game.legalActions = legalActions;
    game.aiView = aiView;
    game.toCall = toCall;
    return game;
  }

  return { createGame: createGame };
});