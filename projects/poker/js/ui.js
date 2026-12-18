/* ui.js — rendering + event wiring only. No game logic decisions; all rules
 * come from engine.js / ai.js. Pure DOM, works from file:// or any origin.
 * Multiway: seats arranged around an oval felt — human at seat 0
 * (bottom-center), AI seats spread around the top arc by seat count. The
 * table is generated from the engine's seats array. */
(function () {
  'use strict';

  var HUMAN = 0;
  var AI_DELAY_MS = 500;
  // presentation timings (ms) — match styles.css
  var FLIP_KICK_MS = 60, FLIP_MS = 500, STAGGER_MS = 150, BANNER_DELAY_MS = 900;
  var BANNER_FOLD_DELAY_MS = 400;
  var CHIP_SIZE = 28;

  // Recognizable celebrity names for AI seats (no duplicates within a game).
  var NAME_POOL = [
    'Dwayne Johnson', 'Ryan Reynolds', 'Sandra Bullock', 'Keanu Reeves',
    'Taylor Swift', 'Beyoncé', 'Drake', 'Billie Eilish', 'Ed Sheeran',
    'Adele', 'LeBron James', 'Stephen Curry', 'Serena Williams',
    'Tom Brady', 'Lionel Messi', 'Cristiano Ronaldo', 'Kobe Bryant',
    'David Beckham', 'Lewis Hamilton', 'Tiger Woods', 'Usain Bolt',
    'Oprah Winfrey', 'Ellen DeGeneres', 'Jimmy Fallon', 'Kevin Hart',
    'Jim Carrey', 'Adam Sandler', 'Sarah Silverman', 'Jerry Seinfeld',
    'Jennifer Lopez', 'Scarlett Johansson', 'Natalie Portman',
    'Emma Watson', 'Meryl Streep', 'Denzel Washington', 'Viola Davis',
    'Idris Elba', 'Chris Hemsworth', 'Chris Evans', 'Zendaya'
  ];

  var game = null;      // local engine game, or remote adapter (multiplayer)
  var remote = false;   // true while playing the online multiplayer table
  var remoteActionTexts = [];
  var lastRemoteHand = -1;
  var aiList = [];      // one AI per AI seat, each with its own seeded rng
  var aiTimer = null;
  var gameSeed = 0;

  // presentation state (never fed back into the engine)
  var lastStreet = 'idle';
  var bannerKey = null, bannerTimer = null;
  var actionCards = []; // per-seat { el } or null

  function $(id) { return document.getElementById(id); }

  function cardEl(card, hidden) {
    var el = document.createElement('div');
    el.className = 'card';
    if (hidden) {
      el.classList.add('hidden-card');
    } else {
      var rank = card[0];
      var suit = card[1];
      var suitChar = { s: '\u2660', h: '\u2665', d: '\u2666', c: '\u2663' }[suit];
      var label = rank === 'T' ? '10' : rank; // display only; internal notation stays 'T'
      el.textContent = label + suitChar;
      if (rank === 'T') { el.classList.add('ten'); }
      el.classList.add((suit === 'h' || suit === 'd') ? 'red' : 'black');
    }
    return el;
  }

  function fmt(n) { return '$' + n.toLocaleString('en-US'); }

  // "You wins" is wrong; every other name takes the third-person verb.
  function verbFor(name) { return name === 'You' ? 'win' : 'wins'; }

  function reducedMotion() {
    return !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  }

  function shuffleNames(rnd) {
    var pool = NAME_POOL.slice();
    for (var i = pool.length - 1; i > 0; i--) {
      var j = Math.floor(rnd() * (i + 1));
      var t = pool[i]; pool[i] = pool[j]; pool[j] = t;
    }
    return pool;
  }

  // ----- turn chip -----
  // Single gold chip that slides (CSS transition on transform) to whichever
  // seat must act; parks at the pot when nobody is to act.
  function seatEl(seat) {
    return seat === HUMAN ? $('human-seat') : $('ai-seat-' + seat);
  }

  function moveTurnChip() {
    var chip = $('turn-chip');
    var table = $('table');
    if (!chip || !table) { return; }
    var st = game.state;
    var targetId = st.actor !== null && seatEl(st.actor) ? 'seat-' + st.actor : 'pot';
    var target = targetId.indexOf('seat-') === 0 ? seatEl(+targetId.slice(5)) : $('pot');
    if (!target) { chip.classList.add('hidden'); return; }
    var tr = table.getBoundingClientRect();
    var rr = target.getBoundingClientRect();
    if (!tr.width || !rr.width) { chip.classList.add('hidden'); return; } // not laid out
    chip.classList.remove('hidden');
    var x, y;
    if (targetId === 'pot') {
      // sit at the table's right edge on the pot line, so it never blocks the
      // result banner or street label. (#pot is a full-width flex child, so
      // anchor to the table rect rather than the pot's own width.)
      x = tr.width - CHIP_SIZE - 22;
      y = rr.top - tr.top + (rr.height - CHIP_SIZE) / 2;
    } else {
      x = rr.left - tr.left + rr.width / 2 + 40;
      y = rr.top - tr.top - 2;
    }
    // keep the chip on the felt even for seats near the table edges
    x = Math.min(x, tr.width - CHIP_SIZE - 4);
    y = Math.max(y, 4);
    chip.style.transform = 'translate(' + Math.round(x) + 'px,' + Math.round(y) + 'px)';
  }

  // Describe an action for the floating card. `pre` is seat state captured
  // before game.act() so amounts reflect what was actually paid.
  function describeAction(action, pre) {
    if (action.action === 'fold') { return 'Fold'; }
    if (action.action === 'check') { return 'Check'; }
    if (action.action === 'call') {
      var paid = Math.min(Math.max(pre.hiBet - pre.bet, 0), pre.stack);
      return 'Call ' + fmt(paid);
    }
    if (action.action === 'raise') {
      var add = Math.min(action.amount, pre.stack);
      var newBet = pre.bet + add;
      if (pre.stack - add <= 0) { return 'All-in ' + fmt(newBet); }
      return 'Raise to ' + fmt(newBet);
    }
    return '';
  }

  // ----- action cards -----
  // Card sits to the LEFT of the acting seat's name. It stays there until
  // that seat's next action replaces it (no fade-out timer). AI seats only —
  // never for the human.
  function removeActionCard(seat) {
    var entry = actionCards[seat];
    if (!entry) { return; }
    if (entry.el.parentNode) { entry.el.parentNode.removeChild(entry.el); }
    actionCards[seat] = null;
  }

  // Clear every action card. Called when a new hand starts so the previous
  // hand's final actions do not linger on the next one.
  function clearActionCards() {
    actionCards = [];
    Array.prototype.forEach.call(document.querySelectorAll('.action-card'), function (el) {
      if (el.parentNode) { el.parentNode.removeChild(el); }
    });
  }

  function positionActionCard(seat) {
    var entry = actionCards[seat];
    if (!entry) { return; }
    var el = seatEl(seat);
    var nameEl = el && el.querySelector('.seat-name');
    var table = $('table');
    if (!nameEl || !table) { return; }
    var tr = table.getBoundingClientRect();
    var nr = nameEl.getBoundingClientRect();
    if (!tr.width || !nr.width) { return; } // not laid out
    var er = entry.el.getBoundingClientRect();
    var x = nr.left - tr.left - er.width - 8;
    var y = nr.top - tr.top + (nr.height - er.height) / 2;
    entry.el.style.left = Math.round(Math.max(x, 4)) + 'px';
    entry.el.style.top = Math.round(y) + 'px';
  }

  function repositionActionCards() {
    if (!game) { return; }
    for (var s = 0; s < game.state.seats.length; s++) { positionActionCard(s); }
  }

  function showActionCard(seat, text) {
    removeActionCard(seat); // the new action replaces the previous card
    var el = document.createElement('div');
    el.className = 'action-card';
    el.textContent = text;
    $('table').appendChild(el); // absolutely positioned within #table
    actionCards[seat] = { el: el };
    positionActionCard(seat);
    if (reducedMotion()) { el.classList.add('static'); }
    void el.offsetWidth; // reflow so the transition runs
    el.classList.add('show'); // 0.5s slide+fade in; no fade-out — it stays
  }

  // ----- showdown reveal -----
  function flipCardEl(card, cardIndex) {
    var wrap = document.createElement('div');
    wrap.className = 'card-flip' + (cardIndex === 1 ? ' stagger' : '');
    var inner = document.createElement('div');
    inner.className = 'flip-inner';
    inner.appendChild(cardEl(null, true)); // back (face down)
    var front = cardEl(card, false); // front (revealed)
    front.classList.add('front');
    inner.appendChild(front);
    wrap.appendChild(inner);
    return wrap;
  }

  // ----- oval seat layout -----
  // Seats sit absolutely around the felt ellipse: percentages of #table so
  // the arrangement scales. Human bottom-center; AI seats on the top arc.
  // Pairs are staggered radially (outer/inner) so seats never overlap at
  // ~390px phone width.
  var AI_SLOT_PCT = {
    1: [{ x: 50, y: 12 }],
    2: [{ x: 22, y: 12 }, { x: 78, y: 12 }],
    3: [{ x: 13, y: 32 }, { x: 50, y: 11 }, { x: 87, y: 32 }],
    // two staggered rows so the seats never touch even at ~84px wide (390px)
    4: [{ x: 13, y: 38 }, { x: 34, y: 13 }, { x: 66, y: 13 }, { x: 87, y: 38 }],
    // 6-seat multiplayer table (5 opponents)
    5: [{ x: 10, y: 38 }, { x: 28, y: 13 }, { x: 50, y: 9 }, { x: 72, y: 13 }, { x: 90, y: 38 }]
  };
  var HUMAN_SLOT_PCT = { x: 50, y: 86 };

  function seatPosition(seat) {
    var st = game.state;
    if (seat === HUMAN) { return HUMAN_SLOT_PCT; }
    var n = st.seats.length; // n seats total = n-1 opponents
    var slots = AI_SLOT_PCT[Math.min(Math.max(n - 1, 1), 5)];
    return slots[(seat - 1) % slots.length];
  }

  function applySeatLayout() {
    var st = game.state;
    var h = $('human-seat');
    h.classList.add('oval-seat');
    applySlot(h, HUMAN_SLOT_PCT);
    for (var i = 1; i < st.seats.length; i++) {
      var el = seatEl(i);
      if (el) { el.classList.add('oval-seat'); applySlot(el, seatPosition(i)); }
    }
  }

  function applySlot(el, pos) {
    el.style.left = pos.x + '%';
    el.style.top = pos.y + '%';
    el.style.bottom = 'auto';
    el.style.right = 'auto';
    el.style.transform = 'translate(-50%, -50%)';
  }

  // ----- AI seat construction -----
  function buildAiSeatHtml(seat) {
    var s = game.state.seats[seat];
    var el = document.createElement('div');
    el.className = 'seat ai-seat';
    el.id = 'ai-seat-' + seat;
    var name = document.createElement('div');
    name.className = 'seat-name';
    name.id = 'ai-name-' + seat;
    name.textContent = s.name;
    var holes = document.createElement('div');
    holes.className = 'hole-cards mini';
    holes.id = 'ai-holes-' + seat;
    var status = document.createElement('div');
    status.className = 'seat-status';
    status.id = 'ai-status-' + seat;
    el.appendChild(name);
    el.appendChild(holes);
    el.appendChild(status);
    return el;
  }

  // Static per-hand SB/BB tags (gold badges). They come straight from the
  // engine's state.sbSeat/state.bbSeat and are rendered every render pass;
  // the engine clears them at showdown, and they never move — the turn chip
  // is the only moving element.
  function blindBadge(st, seat) {
    if (st.sbSeat === seat) { return '<span class="blind-tag sb">SB</span>'; }
    if (st.bbSeat === seat) { return '<span class="blind-tag bb">BB</span>'; }
    return '';
  }

  function renderAiSeat(seat) {
    var st = game.state;
    var s = st.seats[seat];
    var el = seatEl(seat);
    if (!el) { return; }
    var btn = st.button === seat && st.street !== 'showdown' && !s.out && st.handNumber > 0;
    var stackTxt = s.out ? 'OUT' : fmt(s.stack) + (s.bet ? ' (bet ' + fmt(s.bet) + ')' : '');
    var nameEl = el.querySelector('.seat-name');
    nameEl.innerHTML = blindBadge(st, seat) + (btn ? '\uD83D\uDD18 ' : '') +
      '<span class="pname">' + s.name + '</span> <span class="stack" id="ai-stack-' + seat + '">' + stackTxt + '</span>';
    el.classList.toggle('busted', s.out);

    // status line
    var status = '';
    if (s.out) { status = 'out'; }
    else if (s.folded) { status = 'folded'; }
    else if (st.street !== 'showdown' && s.allIn) { status = 'all-in'; }
    else if (s.bet > 0) { status = 'bet ' + fmt(s.bet); }
    $('ai-status-' + seat).textContent = status;

    // hole cards: face down while the hand is live, revealed at EVERY
    // showdown (3D flip for a genuine showdown, plain for fold-wins). Busts
    // and hands not started show nothing.
    var ah = $('ai-holes-' + seat);
    ah.innerHTML = '';
    var inHand = !s.out && s.hole && s.hole.length === 2;
    if (inHand) {
      var reveal = st.street === 'showdown' && !!st.lastResult;
      var genuineShowdown = reveal && !st.lastResult.folded && lastStreet !== 'showdown';
      var losersOut = reveal && st.lastResult.hands && !st.lastResult.hands[seat];
      if (genuineShowdown && !losersOut) {
        s.hole.forEach(function (c, i) { ah.appendChild(flipCardEl(c, i)); });
        setTimeout(function () {
          Array.prototype.forEach.call(ah.querySelectorAll('.card-flip'), function (w) {
            w.classList.add('flipped');
          });
        }, FLIP_KICK_MS);
      } else if (reveal) {
        // fold-win, busted contenders, or a re-render after the flip: plain face-up
        s.hole.forEach(function (c) { ah.appendChild(cardEl(c)); });
      } else {
        s.hole.forEach(function (c) { ah.appendChild(cardEl(c, true)); });
      }
    }
  }

  function buildBannerHtml(r) {
    var st = game.state;
    var parts = [];
    if (r.folded) {
      var wName = st.seats[r.winner].name;
      var line = wName + ' ' + verbFor(wName) + ' ' + fmt(r.amount) + ' (uncontested)';
      // Counterfactual reveal (only the engine sets this, and only when the
      // human won uncontested after a known last folder): a second line says
      // whether the human's hand would have won, lost, or tied.
      var rv = r.reveal;
      if (rv) {
        var you = st.seats[rv.winnerSeat];
        var them = st.seats[rv.loserSeat];
        var glyph = function (h) { return h.best5.join(' '); };
        var youTxt = 'your ' + rv.winnerHand.name + ' (' + glyph(rv.winnerHand) + ')';
        var themTxt = them.name + "'s " + rv.loserHand.name + ' (' + glyph(rv.loserHand) + ')';
        if (rv.tie) {
          line += '<br>It would have been a tie — you both had ' +
            rv.winnerHand.name + ' (' + glyph(rv.winnerHand) + ')';
        } else if (rv.winnerWouldWin) {
          line += '<br>You would have won — ' +
            youTxt + ' beats ' + themTxt;
        } else {
          line += '<br>You would have lost — ' +
            themTxt + ' beats ' + youTxt;
        }
      }
      return line;
    }
    // winners + hand names
    var winNames = (r.winners || []).map(function (w) {
      var nm = st.seats[w].name;
      var hand = r.hands && r.hands[w] ? ' with ' + r.hands[w].name : '';
      return nm + ' ' + verbFor(nm) + hand;
    });
    parts.push(winNames.join(' & ') + ' — ' + fmt(r.amount));
    // side pots
    if (r.pots && r.pots.length > 1) {
      r.pots.forEach(function (p) {
        var names = p.winners.map(function (w) { return st.seats[w].name; }).join(' & ');
        parts.push((p.refund ? 'Uncalled ' : '') + fmt(p.amount) + (p.split ? ' split' : '') + ' → ' + names);
      });
    }
    // hands per contender
    if (r.hands) {
      var hands = [];
      Object.keys(r.hands).forEach(function (k) {
        var h = r.hands[k];
        hands.push(st.seats[+k].name + ': ' + h.name + ' (' + h.best5.join(' ') + ')');
      });
      parts.push(hands.join(' · '));
    }
    return parts.join('<br>');
  }

  function multiStatusText(st) {
    if (!remote) { return ''; }
    var you = game.you || {};
    if (you.waiting) { return 'You are seated at the next hand.'; }
    if (st.street === 'idle') {
      return 'Waiting for players (' + (you.seated_count || 0) + '/' +
        (you.min_players || 2) + ' seated). Share /poker/ to invite.';
    }
    if (!you.seated) { return 'Spectating.'; }
    if (game.legalActions(HUMAN).canAct) { return ''; }
    if (st.actor !== null && st.actor !== undefined && st.seats[st.actor]) {
      return st.seats[st.actor].name + ' to act…';
    }
    return '';
  }

  function renderRemoteBits() {
    if (!remote) { return; }
    var st = game.state;
    var statusEl = $('multi-status');
    if (statusEl) {
      var err = (window.PokerMulti && PokerMulti.error()) || '';
      var text = err || multiStatusText(st);
      statusEl.textContent = text;
      statusEl.classList.toggle('hidden', !text);
    }
    if (st.handNumber !== lastRemoteHand) {
      lastRemoteHand = st.handNumber;
      remoteActionTexts = [];
      clearActionCards();
    }
    var actions = st.seatActions || {};
    for (var s = 1; s < st.seats.length; s++) {
      var txt = actions[String(s)] || '';
      if ((remoteActionTexts[s] || '') !== txt) {
        remoteActionTexts[s] = txt;
        if (txt) { showActionCard(s, txt); }
      }
    }
  }

  function render() {
    var st = game.state;
    $('human-stack').textContent = fmt(st.seats[HUMAN].stack) + (st.seats[HUMAN].bet ? ' (bet ' + fmt(st.seats[HUMAN].bet) + ')' : '');

    // hole cards (human)
    var hh = $('human-holes'); hh.innerHTML = '';
    if (st.seats[HUMAN].hole && st.seats[HUMAN].hole.length === 2) {
      st.seats[HUMAN].hole.forEach(function (c) { hh.appendChild(cardEl(c)); });
    }

    // AI seats
    for (var s = 1; s < st.seats.length; s++) { renderAiSeat(s); }

    // board
    var bc = $('board-cards'); bc.innerHTML = '';
    st.board.forEach(function (c) { bc.appendChild(cardEl(c)); });

    // pot + street + remaining players
    var totalBets = 0;
    st.seats.forEach(function (x) { totalBets += x.bet; });
    $('pot').textContent = 'Pot: ' + fmt(st.pot + totalBets) +
      '  ·  ' + st.activeSeats.length + ' player' + (st.activeSeats.length === 1 ? '' : 's') + ' in';
    $('street-label').textContent = st.street === 'idle' ? '' :
      st.street + (st.actor !== null ? ' — ' + st.seats[st.actor].name + ' to act' : '');

    // human seat header
    var humanBtn = st.button === HUMAN && st.street !== 'showdown' && !st.seats[HUMAN].out && st.handNumber > 0;
    $('human-seat').querySelector('.seat-name').innerHTML =
      blindBadge(st, HUMAN) + 'You' + (humanBtn ? ' \uD83D\uDD18' : '') +
      ' <span class="stack" id="human-stack">' + $('human-stack').textContent + '</span>';

    // result banner — shown on a delay so the showdown flip can finish first
    var banner = $('result-banner');
    if (st.lastResult) {
      var key = st.handNumber + ':' + (st.lastResult.folded ? 'f' : 's');
      if (key !== bannerKey) {
        bannerKey = key;
        if (bannerTimer) { clearTimeout(bannerTimer); }
        banner.classList.add('hidden');
        var html = buildBannerHtml(st.lastResult);
        var delay = st.lastResult.folded ? BANNER_FOLD_DELAY_MS
          : (FLIP_KICK_MS + FLIP_MS + STAGGER_MS * 2 + BANNER_DELAY_MS);
        bannerTimer = setTimeout(function () {
          banner.innerHTML = html;
          banner.classList.remove('hidden');
        }, delay);
      }
    } else {
      bannerKey = null;
      if (bannerTimer) { clearTimeout(bannerTimer); bannerTimer = null; }
      banner.classList.add('hidden');
      banner.innerHTML = '';
    }

    renderRemoteBits();
    moveTurnChip();
    repositionActionCards();
    renderControls();
    renderLog();
    renderGameOver();
  }

  function renderControls() {
    var st = game.state;
    var controls = $('controls');
    var nextHand = $('btn-next-hand');
    if (st.gameOver) {
      controls.classList.add('hidden');
      nextHand.classList.add('hidden');
      return;
    }
    var la = game.legalActions(HUMAN);
    var isTurn = la.canAct;
    if (remote) {
      // Always show the panel so "Leave Table" stays reachable; action
      // buttons stay disabled until it is this player's turn.
      controls.classList.remove('hidden');
      nextHand.classList.add('hidden');
      $('btn-leave-table').classList.remove('hidden');
    } else {
      controls.classList.toggle('hidden', !isTurn && st.street === 'showdown');
      nextHand.classList.toggle('hidden', !(st.street === 'showdown'));
      $('btn-leave-table').classList.add('hidden');
    }

    $('btn-fold').disabled = !la.fold;
    $('btn-check').disabled = !la.check;
    $('btn-check').textContent = la.check ? 'Check' : '';
    $('btn-call').disabled = !la.call;
    $('call-amount').textContent = la.call ? fmt(la.callAmount) : '';
    $('btn-call').style.display = la.call ? '' : 'none';
    $('btn-check').style.display = la.check ? '' : 'none';

    // raise controls
    var rc = $('raise-controls');
    rc.style.visibility = la.canRaise ? 'visible' : 'hidden';
    var slider = $('raise-slider'), num = $('raise-amount');
    var maxAdd = la.maxRaiseAdditional;
    // slider spans min legal raise .. all-in (additional chips beyond current bet+call)
    var minAdd = Math.min(la.minRaiseAdditional, maxAdd);
    slider.min = minAdd; slider.max = maxAdd; slider.step = 1;
    var cur = Math.min(Math.max(+slider.value || minAdd, minAdd), maxAdd);
    slider.value = cur; num.value = cur;
    $('btn-raise').disabled = !la.canRaise || cur < minAdd;
    slider.disabled = !la.canRaise; num.disabled = !la.canRaise;
    rc.dataset.min = minAdd;
  }

  function renderLog() {
    var logEl = $('log');
    var lines = game.state.log;
    logEl.innerHTML = '';
    var lastHand = 0;
    lines.forEach(function (line) {
      var m = line.match(/^Hand #(\d+):/);
      var el = document.createElement('div');
      if (m && +m[1] !== lastHand) {
        lastHand = +m[1];
        el.className = 'hand-sep';
        el.textContent = '— Hand #' + m[1] + ' —';
      } else {
        el.textContent = line.replace(/^Hand #\d+: /, '').replace(/\bT(?=[shdc])/g, '10');
      }
      logEl.appendChild(el);
    });
    logEl.scrollTop = logEl.scrollHeight;
  }

  function renderGameOver() {
    var st = game.state;
    var box = $('gameover');
    if (remote) {
      box.classList.add('hidden');
      return;
    }
    if (st.gameOver) {
      box.classList.remove('hidden');
      var humanWon = st.seats[0].stack > 0;
      $('gameover-text').textContent = humanWon
        ? 'You win the match! Every AI is out of chips.'
        : 'You are out of chips — the AIs win the match.';
    } else {
      box.classList.add('hidden');
    }
  }

  // ----- actions -----
  function doAction(seat, action) {
    if (remote) {
      if (window.PokerMulti) { PokerMulti.clearError(); }
      return game.act(seat, action);
    }
    // snapshot pre-action state so the floating card shows the real amounts
    var st = game.state;
    var hi = 0;
    st.seats.forEach(function (x) { if (x.bet > hi) { hi = x.bet; } });
    var pre = { bet: st.seats[seat].bet, stack: st.seats[seat].stack, hiBet: hi };
    var res = game.act(seat, action);
    if (res.ok) {
      // action cards are for the AI seats only — the player reads their own
      // action from the hand history
      if (seat !== HUMAN) {
        var text = describeAction(action, pre);
        if (text) { showActionCard(seat, text); }
      }
    }
    render();
    if (res.ok && !game.state.gameOver) { maybeAiTurn(); }
    return res;
  }

  function maybeAiTurn() {
    if (remote) { return; }
    var st = game.state;
    if (st.actor !== null && st.actor !== undefined && st.actor !== HUMAN &&
      !st.gameOver && st.street !== 'showdown') {
      if (aiTimer) { return; }
      var seat = st.actor;
      aiTimer = setTimeout(function () {
        aiTimer = null;
        if (game.state.actor !== seat) { return; }
        var d = aiList[seat].decide(game.aiView(seat));
        doAction(seat, d);
      }, AI_DELAY_MS);
    }
  }

  // ----- start screen / new game -----
  function showStart() {
    if (aiTimer) { clearTimeout(aiTimer); aiTimer = null; }
    remote = false;
    game = null;
    remoteActionTexts = [];
    lastRemoteHand = -1;
    clearActionCards();
    bannerKey = null;
    if (bannerTimer) { clearTimeout(bannerTimer); bannerTimer = null; }
    $('gameover').classList.add('hidden');
    $('controls').classList.add('hidden');
    $('btn-next-hand').classList.add('hidden');
    $('multi-status').classList.add('hidden');
    $('table').classList.add('hidden');
    $('ai-seats').innerHTML = '';
    $('start-screen').classList.remove('hidden');
  }

  function startMultiplayer(adapter) {
    if (aiTimer) { clearTimeout(aiTimer); aiTimer = null; }
    remote = true;
    game = adapter;
    lastStreet = 'idle';
    bannerKey = null;
    remoteActionTexts = [];
    lastRemoteHand = -1;
    clearActionCards();
    var row = $('ai-seats');
    row.innerHTML = '';
    for (var i = 1; i < game.state.seats.length; i++) {
      row.appendChild(buildAiSeatHtml(i));
    }
    applySeatLayout();
    $('start-screen').classList.add('hidden');
    $('table').classList.remove('hidden');
    render();
  }

  function startGame(aiCount) {
    if (aiTimer) { clearTimeout(aiTimer); aiTimer = null; }
    remote = false;
    gameSeed = (Date.now() ^ 0x5DEECE66) >>> 0;
    var rnd = PokerDeck.mulberry32(gameSeed);
    var names = ['You'].concat(shuffleNames(rnd).slice(0, aiCount));
    game = PokerEngine.createGame({
      seed: gameSeed,
      numSeats: 1 + aiCount,
      names: names
    });
    // one AI per AI seat, each with its own rng stream (seed ^ offset) so
    // bluff rolls are not correlated
    aiList = [null];
    for (var s = 1; s < game.state.seats.length; s++) {
      aiList.push(PokerAI.createAi({ rng: PokerDeck.mulberry32((gameSeed ^ (0x9E3779B9 + s * 7919)) >>> 0) }));
    }
    // reset presentation state
    lastStreet = 'idle';
    bannerKey = null;
    clearActionCards();
    // build the AI seat row
    var row = $('ai-seats');
    row.innerHTML = '';
    for (var i = 1; i < game.state.seats.length; i++) {
      row.appendChild(buildAiSeatHtml(i));
    }
    applySeatLayout(); // position seats around the oval felt
    $('start-screen').classList.add('hidden');
    $('table').classList.remove('hidden');
    game.newHand();
    render();
    maybeAiTurn();
  }

  function wire() {
    $('btn-fold').addEventListener('click', function () { doAction(HUMAN, { action: 'fold' }); });
    $('btn-check').addEventListener('click', function () { doAction(HUMAN, { action: 'check' }); });
    $('btn-call').addEventListener('click', function () { doAction(HUMAN, { action: 'call' }); });
    $('btn-raise').addEventListener('click', function () {
      var amount = parseInt($('raise-amount').value, 10);
      doAction(HUMAN, { action: 'raise', amount: amount });
    });
    $('raise-slider').addEventListener('input', function () {
      $('raise-amount').value = this.value;
      $('btn-raise').disabled = game.legalActions(HUMAN).canRaise === false ||
        +this.value < +$('raise-controls').dataset.min;
    });
    $('raise-amount').addEventListener('input', function () {
      var slider = $('raise-slider');
      var v = parseInt(this.value, 10);
      if (!isNaN(v)) { slider.value = Math.min(Math.max(v, +slider.min), +slider.max); }
      $('btn-raise').disabled = v < +slider.min || v > game.legalActions(HUMAN).maxRaiseAdditional;
    });
    Array.prototype.forEach.call(document.querySelectorAll('.btn.preset'), function (btn) {
      btn.addEventListener('click', function () {
        var la = game.legalActions(HUMAN);
        if (!la.canRaise) { return; }
        var st = game.state;
        var potSize = st.pot;
        st.seats.forEach(function (x) { potSize += x.bet; });
        var target = btn.dataset.frac === 'all' ? la.maxRaiseAdditional
          : Math.round(potSize * parseFloat(btn.dataset.frac));
        target = Math.min(Math.max(target, la.minRaiseAdditional), la.maxRaiseAdditional);
        $('raise-slider').value = target;
        $('raise-amount').value = target;
        $('btn-raise').disabled = target < la.minRaiseAdditional;
      });
    });
    $('btn-next-hand').addEventListener('click', function () {
      game.newHand();
      clearActionCards(); // fresh hand: drop the previous hand's action cards
      render();
      maybeAiTurn();
    });
    // New Game returns to the start screen so the AI count can change
    $('btn-newgame').addEventListener('click', function () {
      if (remote) {
        if (window.PokerMulti) { PokerMulti.leave(); }
        return;
      }
      showStart();
    });
    $('btn-leave-table').addEventListener('click', function () {
      if (remote && window.PokerMulti) { PokerMulti.leave(); }
    });
    $('btn-start-multi').addEventListener('click', function () {
      if (window.PokerMulti) { PokerMulti.begin(); }
    });

    // start screen: slider + live label + start
    var slider = $('ai-count');
    var label = $('ai-count-label');
    function updateLabel() {
      var n = +slider.value;
      label.textContent = n + ' AI player' + (n === 1 ? '' : 's');
    }
    slider.addEventListener('input', updateLabel);
    updateLabel();
    $('btn-start').addEventListener('click', function () {
      startGame(Math.min(4, Math.max(1, +slider.value || 1)));
    });
  }

  // Interface used by multi/mode.js: multiplayer is a remote adapter with
  // the same shape as the local engine, rendered by the same functions.
  window.PokerUI = {
    startMultiplayer: startMultiplayer,
    showStart: showStart,
    render: render
  };

  // ----- boot: start screen only; the game is created by Start Game -----
  wire();
})();