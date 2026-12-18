"""The `/poker` route: login-gated, non-sandboxed, same-origin.

Run with the standard library runner (the project has no pytest):

    python3 -m unittest tests.miniagent.server.test_poker_route -v

The route serves `projects/poker/` from the real tree — it is a fixed project
directory, not something the route parameters — so these tests read it as it
ships. The point of the route is what it does *not* send: the sandboxed
`Content-Security-Policy` the `/pages` route attaches, which gave the document
a null origin and made its asset requests drop the session cookie.
"""

from __future__ import annotations

import http.client
import tempfile
import threading
import unittest
from pathlib import Path

from miniagent.server.chats import ChatIndex
from miniagent.server.push import PushSender, PushStore
from miniagent.server.server import ChatRegistry, make_server
from miniagent.server.userdata import UserData
from miniagent.server.users import COOKIE_NAME, LoginStore, UserStore


class PokerRouteTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root = Path(tmp.name)
        cls.users = UserStore(root / "users.json", seed=[])
        cls.users.upsert({"id": "alice", "name": "Alice"})
        cls.logins = LoginStore(root / "sessions.json")
        userdata = UserData(root / "data")
        # The registry only builds chats for API routes; nothing here reaches
        # one, so the builder never runs.
        registry = ChatRegistry(lambda user_id: (_ for _ in ()).throw(
            AssertionError("no chat should be built for /poker")))
        cls.httpd = make_server(
            registry, host="127.0.0.1", port=0, users=cls.users,
            logins=cls.logins, userdata=userdata,
            pushes=PushStore(root / "push"),
            push_sender=None, chats_index=ChatIndex(root / "data-chats"),
        )
        thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.httpd.server_close)
        cls.addClassCleanup(thread.join, 5)

    def _request(self, path: str, cookie: str | None = None):
        conn = http.client.HTTPConnection(*self.httpd.server_address,
                                          timeout=10)
        headers = {"Host": "127.0.0.1"}
        if cookie:
            headers["Cookie"] = cookie
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            body = response.read()
            return response.status, dict(response.getheaders()), body
        finally:
            conn.close()

    def test_anonymous_get_redirects_to_poker_login(self):
        status, headers, _ = self._request("/poker/")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/poker/login")

    def test_anonymous_asset_redirects_to_poker_login(self):
        status, headers, _ = self._request("/poker/styles.css")
        self.assertEqual(status, 303)
        self.assertEqual(headers["Location"], "/poker/login")

    def test_directory_without_slash_redirects_to_slashed_form(self):
        token = self.logins.create("alice")
        status, headers, _ = self._request(
            "/poker", cookie=f"{COOKIE_NAME}={token}")
        self.assertEqual(status, 302)
        self.assertTrue(headers["Location"].endswith("/poker/"))

    def test_index_served_without_sandbox_csp(self):
        token = self.logins.create("alice")
        status, headers, body = self._request(
            "/poker/", cookie=f"{COOKIE_NAME}={token}")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        # The whole point of the route: no sandboxed origin, so relative asset
        # URLs are same-origin and carry the cookie.
        self.assertNotIn("Content-Security-Policy", headers)
        expected = (Path(__file__).resolve().parents[3] / "projects"
                    / "poker" / "index.html").read_bytes()
        self.assertEqual(body, expected)

    def test_asset_is_served_same_origin(self):
        token = self.logins.create("alice")
        status, headers, body = self._request(
            "/poker/styles.css", cookie=f"{COOKIE_NAME}={token}")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Content-Type"], "text/css; charset=utf-8")
        self.assertTrue(body)

    def test_traversal_is_refused(self):
        token = self.logins.create("alice")
        for path in ("/poker/../../server/server.py",
                     "/poker/%2e%2e/%2e%2e/server/server.py"):
            status, _, _ = self._request(path,
                                         cookie=f"{COOKIE_NAME}={token}")
            self.assertEqual(status, 404, path)


if __name__ == "__main__":
    unittest.main()