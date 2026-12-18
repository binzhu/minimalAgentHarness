/* multi/mode.js — controller for the online multiplayer table.
 *
 * It turns the server's per-player view into the little "game" interface
 * ui.js expects (state, legalActions, act, newHand), polls for updates, and
 * asks PokerUI to render. No rules live here: the Python server decides
 * everything. */
(function (root) {
  'use strict';

  var POLL_MS = 1000;
  var view = null;
  var timer = null;
  var active = false;
  var errorText = '';
  var adapter = null;
  var started = false;

  function fullLegal(la) {
    la = la || {};
    return {
      canAct: !!la.canAct,
      fold: !!la.fold,
      check: !!la.check,
      call: !!la.call,
      callAmount: la.callAmount || 0,
      canRaise: !!la.canRaise,
      minRaiseAdditional: la.minRaiseAdditional || 0,
      maxRaiseAdditional: la.maxRaiseAdditional || 0
    };
  }

  function makeAdapter(firstView) {
    var a = {
      isRemote: true,
      state: firstView.state,
      you: firstView.you,
      table: firstView.table,
      legalActions: function () { return fullLegal(view && view.legal); },
      act: function (seat, action) {
        PokerClient.act(action).then(function (res) {
          if (res.status !== 200 || !res.data) {
            errorText = (res.data && res.data.message) || 'Action failed.';
          } else {
            errorText = res.data.ok ? '' : (res.data.error || 'Action failed.');
            if (res.data.view) { adopt(res.data.view); }
          }
          paint();
        }).catch(function () {
          errorText = 'Network error. Retrying…';
          paint();
        });
        return { ok: true };
      },
      newHand: function () { /* the server deals the next hand */ },
      aiView: function () { return null; }
    };
    return a;
  }

  function adopt(nextView) {
    view = nextView;
    if (adapter) {
      adapter.state = nextView.state;
      adapter.you = nextView.you;
      adapter.table = nextView.table;
      adapter.config = nextView.config;
    }
  }

  function paint() {
    if (!view) { return; }
    var status = document.getElementById('multi-status');
    if (status && errorText) {
      status.textContent = errorText;
      status.classList.remove('hidden');
    }
    if (root.PokerUI) { root.PokerUI.render(); }
  }

  function stopPolling() {
    if (timer) { clearInterval(timer); timer = null; }
  }

  function poll() {
    if (!active) { return; }
    PokerClient.state().then(function (res) {
      if (!active) { return; }
      if (res.status === 401) {
        stopPolling();
        active = false;
        setAccount(null);
        if (root.PokerUI) { root.PokerUI.showStart(); }
        renderInfo('Your session ended. Sign in again to play multiplayer.');
        return;
      }
      if (res.status === 200 && res.data) {
        adopt(res.data);
        if (!started && view.you && view.you.seated) {
          // The hand that was running when we joined has finished: take a
          // seat and show the table.
          started = true;
          adapter = makeAdapter(view);
          if (root.PokerUI) { root.PokerUI.startMultiplayer(adapter); }
          paint();
        } else if (started) {
          paint();
        }
      }
    }).catch(function () { /* keep polling */ });
  }

  function startPolling() {
    stopPolling();
    active = true;
    timer = setInterval(poll, POLL_MS);
  }

  function renderInfo(text) {
    var info = document.getElementById('multi-info');
    if (info) { info.innerHTML = text; }
  }

  function setAccount(me) {
    var name = document.getElementById('account-name');
    var login = document.getElementById('btn-login');
    var logout = document.getElementById('btn-logout');
    if (name) { name.textContent = me && me.name ? me.name : ''; }
    if (login) { login.classList.toggle('hidden', !!me); }
    if (logout) { logout.classList.toggle('hidden', !me); }
  }

  function loadInfo() {
    if (!root.PokerClient) { return; }
    PokerClient.me().then(function (res) {
      if (res.status === 401) {
        setAccount(null);
        renderInfo('<a href="/poker/login/google">Sign in with Google to play multiplayer</a>');
        return;
      }
      if (res.status !== 200 || !res.data) { return; }
      var me = res.data.me || {};
      setAccount(me);
      var info = document.getElementById('multi-info');
      if (!info) { return; }
      info.textContent = 'Signed in as ' + me.name + ' · Balance $' +
        Number(me.balance || 0).toLocaleString('en-US') +
        ' · One shared table';
    }).catch(function () { /* offline: leave the info empty */ });
  }

  function begin() {
    errorText = '';
    started = false;
    if (!root.PokerClient || !root.PokerUI) { return; }
    PokerClient.me().then(function (res) {
      if (res.status === 401) {
        setAccount(null);
        renderInfo('<a href="/poker/login/google">Sign in with Google to play multiplayer</a>');
        return;
      }
      if (res.status !== 200 || !res.data) {
        renderInfo('Could not reach the poker server.');
        return;
      }
      return PokerClient.join().then(function (joined) {
        if (joined.status !== 200 || !joined.data) {
          renderInfo((joined.data && joined.data.error) || 'Could not join the table.');
          return;
        }
        if (joined.data.ok === false) {
          renderInfo(joined.data.error || 'Could not join the table.');
          return;
        }
        view = joined.data.view;
        if (view.you && view.you.seated) {
          started = true;
          adapter = makeAdapter(view);
          root.PokerUI.startMultiplayer(adapter);
        } else {
          renderInfo('The table is in a hand — you will be seated at the next hand.');
        }
        startPolling();
      });
    }).catch(function () {
      renderInfo('Could not reach the poker server.');
    });
  }

  function leave() {
    active = false;
    started = false;
    stopPolling();
    if (root.PokerClient) {
      PokerClient.leave().catch(function () {});
    }
    view = null;
    adapter = null;
    errorText = '';
    if (root.PokerUI) { root.PokerUI.showStart(); }
    loadInfo();
  }

  root.PokerMulti = {
    begin: begin,
    leave: leave,
    logout: function () {
      stopPolling();
      active = false;
      started = false;
      view = null;
      adapter = null;
      errorText = '';
      if (root.PokerUI) { root.PokerUI.showStart(); }
      PokerClient.logout().then(loadInfo).catch(loadInfo);
    },
    error: function () { return errorText; },
    clearError: function () { errorText = ''; }
  };

  function wireAccount() {
    var logout = document.getElementById('btn-logout');
    if (logout) {
      logout.addEventListener('click', function () { root.PokerMulti.logout(); });
    }
  }

  function init() {
    wireAccount();
    loadInfo();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }
})(window);
