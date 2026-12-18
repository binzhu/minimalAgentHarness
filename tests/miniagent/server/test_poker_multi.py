"""Multiplayer poker: rules engine, shared table, balances and routes.

    python3 -m unittest tests.miniagent.server.test_poker_multi -v
"""

from __future__ import annotations

import http.client
import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from miniagent.config import PokerSettings
from miniagent.poker import PokerService, engine
from miniagent.poker import cards
from miniagent.server.chats import ChatIndex
from miniagent.server.push import PushStore
from miniagent.server.server import ChatRegistry, make_server
from miniagent.server.userdata import UserData
from miniagent.server.users import COOKIE_NAME, LoginStore, UserStore


def _play_out(game, max_steps=500):
    """Take legal check/call actions until the hand reaches showdown."""
    for _ in range(max_steps):
        st = game["state"]
        if st["street"] == "showdown":
            return True
        actor = st["actor"]
        if actor is None:
            return st["street"] == "showdown"
        la = engine.legal_actions(game, actor)
        action = {"action": "check"} if la["check"] else {"action": "call"}
        res = engine.act(game, actor, action)
        if not res["ok"]:
            raise AssertionError(res["error"])
    return False


class EngineTest(unittest.TestCase):
    def test_evaluator_ranks_hands(self):
        sf = cards.evaluate(["As", "Ks", "Qs", "Js", "Ts", "2d", "3c"])
        quads = cards.evaluate(["Ah", "Ad", "Ac", "As", "Kd", "2c", "3h"])
        pair = cards.evaluate(["Ah", "Ad", "Kc", "Qs", "Jd", "2c", "3h"])
        self.assertEqual(sf["category"], 9)
        self.assertEqual(quads["category"], 8)
        self.assertGreater(sf["score"], quads["score"])
        self.assertGreater(quads["score"], pair["score"])

    def test_three_way_hand_conserves_chips(self):
        game = engine.create_game(num_seats=3, sb=2, bb=4, stack=100,
                                  rng=cards_shuffle_rng(7), multiplayer=True)
        st = game["state"]
        st["seats"][0]["stack"] = 100
        st["seats"][1]["stack"] = 50
        st["seats"][2]["stack"] = 100
        self.assertTrue(engine.new_hand(game))
        self.assertTrue(_play_out(game))
        total = sum(s["stack"] for s in st["seats"])
        self.assertEqual(total, 250)
        self.assertIsNotNone(st["lastResult"])
        # pot money is fully paid out
        self.assertEqual(st["pot"], 0)

    def test_everyone_all_in_gets_a_result(self):
        game = engine.create_game(num_seats=3, sb=2, bb=4, stack=10,
                                  rng=cards_shuffle_rng(11), multiplayer=True)
        st = game["state"]
        for s in st["seats"]:
            s["stack"] = 10
        self.assertTrue(engine.new_hand(game))
        # first actor shoves, everyone else calls
        while st["street"] != "showdown":
            actor = st["actor"]
            la = engine.legal_actions(game, actor)
            act = ({"action": "raise", "amount": la["maxRaiseAdditional"]}
                   if la["canRaise"] else {"action": "call"})
            self.assertTrue(engine.act(game, actor, act)["ok"])
        self.assertEqual(sum(s["stack"] for s in st["seats"]), 30)
        self.assertFalse(st["gameOver"])  # multiplayer never ends the game


def cards_shuffle_rng(seed):
    state = {"a": seed}

    def rng():
        state["a"] = (state["a"] * 1103515245 + 12345) & 0x7FFFFFFF
        return state["a"] / 0x7FFFFFFF
    return rng


class TableTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.now = [1000.0]
        self.settings = PokerSettings(start_stack=1000, top_up=1000,
                                      max_seats=4, min_players=2,
                                      turn_seconds=10, hand_delay_seconds=5)
        self.service = PokerService(
            self.settings, Path(self.tmp.name) / "poker_player.json",
            Path(self.tmp.name) / "sessions.json")
        self.service.table.clock = lambda: self.now[0]
        self.service.table.rng = cards_shuffle_rng(5)
        self.a = self.service.players.ensure_google(
            {"name": "Ann", "email": "ann@example.com", "subject": "111"})
        self.b = self.service.players.ensure_google(
            {"name": "Ben", "email": "ben@example.com", "subject": "222"})

    def test_first_login_adds_player_row(self):
        data = json.loads(
            (Path(self.tmp.name) / "poker_player.json").read_text())
        self.assertIn(self.a["id"], data["players"])
        self.assertEqual(data["players"][self.a["id"]]["balance"], 1000)

    def test_join_starts_hand_and_hides_opponent_cards(self):
        self.assertEqual(self.service.join(self.a["id"])["ok"], True)
        self.assertTrue(self.service.join(self.a["id"])["ok"])
        view_b = self.service.view(self.b)
        self.assertEqual(view_b["state"]["street"], "idle")
        self.assertTrue(self.service.join(self.b["id"])["ok"])
        va = self.service.view(self.a)
        vb = self.service.view(self.b)
        self.assertEqual(va["state"]["street"], "preflop")
        self.assertEqual(len(va["state"]["seats"][0]["hole"]), 2)
        self.assertEqual(len(va["state"]["seats"][1]["hole"]), 2)
        # each player sees their own cards; the other seat is a placeholder
        self.assertEqual(va["state"]["seats"][1]["hole"], ["??", "??"])
        self.assertEqual(vb["state"]["seats"][1]["hole"], ["??", "??"])
        self.assertNotEqual(va["state"]["seats"][0]["hole"], ["??", "??"])
        # the action belongs to the small blind (heads-up: button acts first)
        actor_view = va if va["legal"]["canAct"] else vb
        self.assertTrue(actor_view["legal"]["canAct"])

    def test_timeout_auto_checks_or_folds(self):
        self.service.join(self.a["id"])
        self.service.join(self.b["id"])
        va = self.service.view(self.a)
        vb = self.service.view(self.b)
        actor_id = self.a["id"] if va["legal"]["canAct"] else self.b["id"]
        self.now[0] += 11
        res = self.service.act(actor_id, {"action": "fold"})
        # after the timeout the turn has already moved on
        self.assertFalse(res["ok"])
        self.assertEqual(self.service.view(self.a)["state"]["street"],
                         "showdown")

    def test_settlement_writes_balance_and_next_hand_starts(self):
        self.service.join(self.a["id"])
        self.service.join(self.b["id"])
        view = self.service.view(self.a)
        if not view["legal"]["canAct"]:
            view = self.service.view(self.b)
            actor_id = self.b["id"]
        else:
            actor_id = self.a["id"]
        self.assertTrue(self.service.act(actor_id, {"action": "fold"})["ok"])
        balances = (self.service.players.balance(self.a["id"]),
                    self.service.players.balance(self.b["id"]))
        self.assertEqual(sum(balances), 2000)
        self.now[0] += 6
        # next hand begins automatically after the delay
        view = self.service.view(self.a)
        self.assertEqual(view["state"]["street"], "preflop")
        self.assertEqual(view["state"]["handNumber"], 2)

    def test_empty_balance_is_topped_up_on_join(self):
        self.service.players.set_balance(self.a["id"], 0)
        self.assertTrue(self.service.join(self.a["id"])["ok"])
        self.assertEqual(self.service.players.balance(self.a["id"]), 1000)

    def test_short_stack_all_in_keeps_total_chips(self):
        self.service.players.set_balance(self.a["id"], 4)
        self.service.players.set_balance(self.b["id"], 1000)
        self.service.join(self.a["id"])
        self.service.join(self.b["id"])
        for _ in range(100):
            view = self.service.view(self.a)
            if view["state"]["street"] == "showdown":
                break
            who = (self.a, view) if view["legal"]["canAct"] else (
                self.b, self.service.view(self.b))
            la = who[1]["legal"]
            act = {"action": "check"} if la["check"] else {"action": "call"}
            self.assertTrue(self.service.act(who[0]["id"], act)["ok"])
        total = (self.service.players.balance(self.a["id"])
                 + self.service.players.balance(self.b["id"]))
        # a busted player is topped up to 1000, so the total is at least
        # the two starting stacks minus what the short stack never had
        self.assertIn(total, (1004, 2000))
        self.assertGreaterEqual(self.service.players.balance(self.a["id"]), 0)
        self.assertGreater(self.service.players.balance(self.a["id"]), 0)


class PokerRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.root = root
        cls.users = UserStore(root / "users.json", seed=[])
        cls.users.upsert({"id": "alice", "name": "Alice"})
        cls.logins = LoginStore(root / "sessions.json")
        userdata = UserData(root / "data")
        registry = ChatRegistry(lambda user_id: (_ for _ in ()).throw(
            AssertionError("no chat should be built for /poker")))
        cls.poker = PokerService(
            PokerSettings(start_stack=1000, top_up=1000, max_seats=4,
                          turn_seconds=60, hand_delay_seconds=60),
            root / "poker_player.json", root / "poker_sessions.json")
        cls.poker.table.rng = cards_shuffle_rng(3)
        cls.httpd = make_server(
            registry, host="127.0.0.1", port=0, users=cls.users,
            logins=cls.logins, userdata=userdata,
            pushes=PushStore(root / "push"), push_sender=None,
            chats_index=ChatIndex(root / "data-chats"), poker=cls.poker,
        )
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(thread.join, 5)

    def _request(self, method: str, path: str, cookie: str | None = None,
                 body: dict | None = None):
        conn = http.client.HTTPConnection(*self.httpd.server_address,
                                          timeout=10)
        headers = {"Host": "127.0.0.1"}
        if cookie:
            headers["Cookie"] = cookie
        payload = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=payload, headers=headers)
            response = conn.getresponse()
            raw = response.read()
            parsed = None
            if raw:
                try:
                    parsed = json.loads(raw)
                except ValueError:
                    parsed = None
            return response.status, dict(response.getheaders()), raw, parsed
        finally:
            conn.close()

    def _poker_cookie(self, subject: str, name: str) -> str:
        player = self.poker.players.ensure_google(
            {"name": name, "email": f"{name}@example.com",
             "subject": subject})
        token = self.poker.create_session(player["id"])
        return f"miniagent_poker_session={token}"

    def test_poker_login_page_is_public(self):
        status, _, raw, _ = self._request("GET", "/poker/login")
        self.assertEqual(status, 200)
        self.assertIn(b"Texas Hold'em", raw)

    def test_poker_only_cookie_plays_without_agent_account(self):
        cookie = self._poker_cookie("9001", "Guest")
        status, _, _, data = self._request("GET", "/poker/api/me", cookie)
        self.assertEqual(status, 200)
        self.assertEqual(data["me"]["name"], "Guest")
        self.assertEqual(data["me"]["balance"], 1000)
        status, _, raw, _ = self._request("GET", "/poker/", cookie)
        self.assertEqual(status, 200)
        self.assertIn(b"Start Multiplayer", raw)
        # the poker cookie does not open the agent
        status, _, _, _ = self._request("GET", "/chats", cookie)
        self.assertEqual(status, 401)

    def test_agent_user_gets_poker_row_and_can_join(self):
        normal = f"{COOKIE_NAME}={self.logins.create('alice')}"
        status, _, _, data = self._request("GET", "/poker/api/me", normal)
        self.assertEqual(status, 200)
        self.assertEqual(data["me"]["balance"], 1000)
        rows = self.poker.players.all()
        self.assertTrue(any(r["name"] == "Alice" for r in rows))
        # users.json was not changed (no new agent account)
        self.assertEqual([u["id"] for u in self.users.all()], ["alice"])

    def test_two_players_join_and_act(self):
        ca = self._poker_cookie("7001", "PokerA")
        cb = self._poker_cookie("7002", "PokerB")
        status, _, _, joined = self._request("POST", "/poker/api/join", ca, {})
        self.assertEqual(status, 200)
        status, _, _, joined = self._request("POST", "/poker/api/join", cb, {})
        self.assertEqual(status, 200)
        view = joined["view"]
        self.assertEqual(view["state"]["street"], "preflop")
        # `view` is player B's perspective; seat 0 is always the viewer
        turn_cookie = cb if view["legal"]["canAct"] else ca
        other_cookie = cb if turn_cookie == ca else ca
        # other player's action is refused
        status, _, _, res = self._request(
            "POST", "/poker/api/action", other_cookie,
            {"action": "fold"})
        self.assertEqual(status, 200)
        self.assertFalse(res["ok"])
        status, _, _, res = self._request(
            "POST", "/poker/api/action", turn_cookie, {"action": "fold"})
        self.assertEqual(status, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["view"]["state"]["street"], "showdown")
        self.assertTrue(any(r["id"].startswith("g")
                            for r in self.poker.players.all()))

    def test_action_requires_poker_identity(self):
        status, _, _, _ = self._request(
            "POST", "/poker/api/action", None, {"action": "fold"})
        self.assertEqual(status, 401)
        status, _, _, _ = self._request("GET", "/poker/api/state")
        self.assertEqual(status, 401)

    def test_poker_google_route_without_client_is_unavailable(self):
        status, _, _, data = self._request("GET", "/poker/login/google")
        self.assertEqual(status, 503)
        self.assertEqual(data["error"], "poker_login_unavailable")

    def test_poker_google_redirect_uri_is_derived(self):
        from miniagent.server import oauth
        client = oauth.Client(client_id="id", client_secret="secret",
                              redirect_uri="https://example.test/login/google")
        poker_client = self.poker.google_client(client)
        self.assertEqual(poker_client.redirect_uri,
                         "https://example.test/poker/login/google")
        self.assertEqual(client.redirect_uri,
                         "https://example.test/login/google")


class GoogleSingleLoginTest(unittest.TestCase):
    """One Google login: unknown accounts are refused, and offered poker."""

    @classmethod
    def setUpClass(cls) -> None:
        from miniagent.server import oauth

        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.users = UserStore(root / "users.json", seed=[])
        cls.users.upsert({"id": "alice", "name": "Alice",
                          "email": "alice@example.com"})
        cls.logins = LoginStore(root / "sessions.json")
        userdata = UserData(root / "data")
        registry = ChatRegistry(lambda user_id: (_ for _ in ()).throw(
            AssertionError("no chat should be built for /poker")))
        cls.poker = PokerService(
            PokerSettings(start_stack=1000, top_up=1000, max_seats=4,
                          turn_seconds=60, hand_delay_seconds=60),
            root / "poker_player.json", root / "poker_sessions.json")
        client = oauth.Client(client_id="id", client_secret="secret",
                              redirect_uri="http://127.0.0.1/login/google")
        cls.httpd = make_server(
            registry, host="127.0.0.1", port=0, users=cls.users,
            logins=cls.logins, userdata=userdata,
            pushes=PushStore(root / "push"), push_sender=None,
            chats_index=ChatIndex(root / "data-chats"), poker=cls.poker,
            google=client,
        )
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(thread.join, 5)

    def _callback(self, profile: dict):
        conn = http.client.HTTPConnection(*self.httpd.server_address,
                                          timeout=10)
        headers = {
            "Host": "127.0.0.1",
            "Cookie": "miniagent_oauth=state1.verifier1",
        }
        tokens = {"access_token": "token"}
        try:
            with patch("miniagent.server.oauth.exchange",
                       return_value=tokens), \
                 patch("miniagent.server.oauth.userinfo",
                       return_value=profile):
                conn.request("GET", "/login/google?code=abc&state=state1",
                             headers=headers)
                response = conn.getresponse()
                raw = response.read()
                return response.status, response.headers.get_all("Set-Cookie") or [], raw
        finally:
            conn.close()

    def test_unknown_google_user_is_offered_poker_with_cookie(self):
        status, cookies, raw = self._callback({
            "sub": "sub-stranger", "email": "stranger@example.com",
            "name": "Stranger", "email_verified": True,
        })
        self.assertEqual(status, 400)
        self.assertIn(b"care to play some poker", raw)
        self.assertIn(b'href=\"/poker/\"', raw)
        # no agent cookie: the visitor cannot enter the agent
        self.assertFalse(any(c.startswith("miniagent_session=") for c in cookies))
        poker = [c for c in cookies
                 if c.startswith("miniagent_poker_session=")]
        self.assertEqual(len(poker), 1)
        self.assertIn("Path=/poker", poker[0])
        cookie = poker[0].split(";", 1)[0]
        # the poker cookie from the refusal page works right away
        conn = http.client.HTTPConnection(*self.httpd.server_address,
                                          timeout=10)
        try:
            conn.request("GET", "/poker/api/me", headers={
                "Host": "127.0.0.1", "Cookie": cookie})
            response = conn.getresponse()
            data = json.loads(response.read())
        finally:
            conn.close()
        self.assertEqual(response.status, 200)
        self.assertEqual(data["me"]["name"], "Stranger")
        self.assertEqual(data["me"]["balance"], 1000)
        rows = self.poker.players.all()
        self.assertTrue(any(r["id"].startswith("g") for r in rows))
        self.assertEqual([u["id"] for u in self.users.all()], ["alice"])

    def test_known_google_user_still_enters_agent(self):
        status, cookies, _ = self._callback({
            "sub": "sub-alice", "email": "alice@example.com",
            "name": "Alice", "email_verified": True,
        })
        self.assertEqual(status, 303)
        self.assertTrue(any(c.startswith("miniagent_session=")
                            for c in cookies))
        self.assertFalse(any(c.startswith("miniagent_poker_session=")
                             for c in cookies))


if __name__ == "__main__":
    unittest.main()
