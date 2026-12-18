/* multi/client.js — HTTP calls for the online multiplayer table.
 * No DOM, no game logic: each call returns {status, data}. */
(function (root) {
  'use strict';

  function request(path, body) {
    var opts = {
      method: body === undefined ? 'GET' : 'POST',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch('/poker/api/' + path, opts).then(function (res) {
      return res.text().then(function (text) {
        var data = null;
        try { data = text ? JSON.parse(text) : null; } catch (e) { data = null; }
        return { status: res.status, data: data };
      });
    });
  }

  root.PokerClient = {
    me: function () { return request('me'); },
    state: function () { return request('state'); },
    join: function () { return request('join', {}); },
    leave: function () { return request('leave', {}); },
    act: function (action) { return request('action', action); },
    logout: function () { return request('logout', {}); }
  };
})(window);
