"""Push notifications: subscription storage and the send path.

Run with the standard library runner (the project has no pytest):

    python3 -m unittest tests.miniagent.server.test_push -v
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

from miniagent.server.push import PushSender, PushStore

SUB = {"endpoint": "https://push.example.com/abc",
       "keys": {"p256dh": "p256dh-key", "auth": "auth-key"}}


class Waiter:
    """The sender fires and forgets in a daemon thread; join on its threads."""

    @staticmethod
    def settle(sender: PushSender, timeout: float = 2.0) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            threads = [t for t in __import__("threading").enumerate()
                       if t.name == "push" and t.is_alive()]
            if not threads:
                return
            time.sleep(0.02)


class PushStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "alice" / "push" / "subscriptions.json"

    def test_add_and_for_user(self) -> None:
        store = PushStore(self.dir)
        self.assertTrue(store.add("alice", SUB))
        self.assertEqual(store.for_user("alice"), [SUB])
        self.assertTrue(store.subscribed("alice"))
        self.assertFalse(store.subscribed("bob"))

    def test_resubscribe_replaces_not_stacks(self) -> None:
        store = PushStore(self.dir)
        store.add("alice", SUB)
        store.add("alice", dict(SUB))
        self.assertEqual(len(store.for_user("alice")), 1)

    def test_remove(self) -> None:
        store = PushStore(self.dir)
        store.add("alice", SUB)
        self.assertTrue(store.remove("alice", SUB["endpoint"]))
        self.assertFalse(store.remove("alice", SUB["endpoint"]))
        self.assertEqual(store.for_user("alice"), [])

    def test_rejects_non_https_and_keyless(self) -> None:
        store = PushStore(self.dir)
        bad = {"endpoint": "http://push.example.com/abc",
               "keys": {"p256dh": "p", "auth": "a"}}
        self.assertFalse(store.add("alice", bad))
        self.assertFalse(store.add("alice", {"endpoint": "https://x", "keys": {}}))
        self.assertFalse(store.add("alice", {"endpoint": "https://x"}))
        self.assertEqual(store.for_user("alice"), [])

    def test_round_trip_through_a_new_store(self) -> None:
        PushStore(self.dir).add("alice", SUB)
        reloaded = PushStore(self.dir)
        self.assertEqual(reloaded.for_user("alice"), [SUB])
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 1)

    def test_broken_file_is_not_fatal(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        store = PushStore(self.dir)
        self.assertEqual(store.for_user("alice"), [])
        store.add("alice", SUB)  # and it recovers
        self.assertEqual(PushStore(self.dir).for_user("alice"), [SUB])


class PushSenderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp())
        self.store = PushStore(self.dir)
        self.sent: list[tuple[dict, dict]] = []

    def _fake(self, fail=None):
        def fake_webpush(sub, **kwargs):
            self.sent.append((sub, kwargs))
            if fail is not None:
                raise fail
        return fake_webpush

    def _sender(self, fail=None) -> PushSender:
        return PushSender(self.store, webpush=self._fake(fail))

    def test_notify_sends_full_untruncated_payload(self) -> None:
        self.store.add("alice", SUB)
        sender = self._sender()
        sender.notify("alice", "Franky", "x" * 500, url="/?chat=c1", tag="t1")
        Waiter.settle(sender)
        self.assertEqual(len(self.sent), 1)
        payload = json.loads(self.sent[0][1]["data"])
        self.assertEqual(payload["title"], "Franky")
        # The payload carries the whole message -- no truncation.
        self.assertEqual(payload["body"], "x" * 500)
        self.assertEqual(payload["url"], "/?chat=c1")
        self.assertEqual(payload["tag"], "t1")
        # VAPID claims ride along, and the key file was generated on first run.
        self.assertIn("sub", self.sent[0][1]["vapid_claims"])
        keys = json.loads((self.dir / "alice" / "push" / "vapid.json")
                          .read_text(encoding="utf-8"))
        self.assertTrue(keys["public"] and keys["private"])

    def test_notify_without_body_omits_body_key(self) -> None:
        self.store.add("alice", SUB)
        sender = self._sender()
        # An empty body leaves the key out of the payload entirely.
        sender.notify("alice", "Franky", url="/?chat=c1", tag="t1")
        Waiter.settle(sender)
        self.assertEqual(len(self.sent), 1)
        payload = json.loads(self.sent[0][1]["data"])
        self.assertEqual(payload["title"], "Franky")
        self.assertNotIn("body", payload)
        self.assertEqual(payload["url"], "/?chat=c1")
        self.assertEqual(payload["tag"], "t1")

    def test_empty_string_body_is_also_omitted(self) -> None:
        self.store.add("alice", SUB)
        sender = self._sender()
        sender.notify("alice", "Franky", "")
        Waiter.settle(sender)
        self.assertEqual(len(self.sent), 1)
        payload = json.loads(self.sent[0][1]["data"])
        self.assertNotIn("body", payload)

    def test_sw_push_handler_shows_title_and_body(self) -> None:
        # sw.js must pass both title and body to showNotification (the banner
        # shows the full message) while also keeping the text in the
        # notification `data`, and must syntax-check cleanly (node --check).
        import shutil
        import subprocess

        sw = Path(__file__).resolve().parents[3] / "miniagent" / "web" / "sw.js"
        text = sw.read_text(encoding="utf-8")
        # The banner carries title and body as top-level options ...
        options_block = text.split("const options = {", 1)[1].split("};", 1)[0]
        head = options_block.split("data:")[0]
        self.assertIn('title: info.title || "Franky",', head)
        self.assertIn('body: info.body || "",', head)
        # ... and the same text is still available in `data`.
        self.assertIn('data: { url: info.url || "/", body: info.body || "" },', text)
        if shutil.which("node") is None:
            self.skipTest("node not installed; skipping node --check")
        result = subprocess.run(["node", "--check", str(sw)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drawer_bell_toggles_notifications(self) -> None:
        # The bell in the chat drawer is the one and only notifications
        # trigger: app.js must wire it to requestPermission/subscribe and to
        # an unsubscribe path, must NOT auto-prompt at startup, and the
        # drawer must re-check the state every time it opens. All files must
        # still syntax-check (node --check).
        import shutil
        import subprocess

        web = Path(__file__).resolve().parents[3] / "miniagent" / "web"
        app = (web / "app.js").read_text(encoding="utf-8")
        chatlist = (web / "chatlist.js").read_text(encoding="utf-8")

        # No startup permission ask: the auto-prompt in initPush is gone and
        # requestPermission only appears inside the bell's toggle path.
        init_push = app.split("async function initPush()", 1)[1].split("}", 1)[0]
        self.assertNotIn("requestPermission", init_push)
        self.assertNotIn("pushSubscribe", init_push)

        # The bell toggle exists and drives all three paths.
        self.assertIn("async function pushToggle()", app)
        self.assertIn("Notification.requestPermission()", app)
        self.assertIn("pushSubscribe()", app)
        self.assertIn('"/push/unsubscribe"', app)
        self.assertIn("sub.unsubscribe()", app)
        self.assertIn("Notification.permission === \"denied\"", app)

        # The state comes from permission plus the localStorage cache and is
        # re-checked on drawer open via the mount's onOpen hook.
        self.assertIn("PUSH_SUB_KEY", app)
        self.assertIn("localStorage.getItem(PUSH_SUB_KEY)", app)
        self.assertIn("function pushEnabled()", app)
        self.assertIn("Notification.permission === \"granted\"", app)
        self.assertIn("onOpen: refreshPushBell", app)
        self.assertIn("onOpen()", chatlist)
        self.assertIn("opts.onOpen", chatlist)

        if shutil.which("node") is None:
            self.skipTest("node not installed; skipping node --check")
        result = subprocess.run(
            ["node", "--check", str(web / "app.js"),
             str(web / "chatlist.js"), str(web / "sw.js")],
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_subscriptions_sends_nothing(self) -> None:
        self._sender().notify("nobody", "Franky", "hi")
        time.sleep(0.2)
        self.assertEqual(self.sent, [])

    def test_gone_subscription_is_pruned(self) -> None:
        from pywebpush import WebPushException

        class Response:
            status_code = 410
            text = "Subscription gone"

        self.store.add("alice", SUB)
        self.store.add("alice", {"endpoint": "https://push.example.com/other",
                                 "keys": {"p256dh": "p", "auth": "a"}})
        sender = PushSender(self.store,
                            webpush=self._fake(WebPushException("gone", Response())))
        sender.notify("alice", "Franky", "hi")
        deadline = time.time() + 2.0
        while time.time() < deadline and self.store.subscribed("alice"):
            time.sleep(0.02)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.store.for_user("alice"), [])

    def test_other_failure_keeps_subscription(self) -> None:
        class Response:
            status_code = 500
            text = "boom"

        from pywebpush import WebPushException

        self.store.add("alice", SUB)
        sender = PushSender(self.store,
                            webpush=self._fake(WebPushException("boom", Response())))
        sender.notify("alice", "Franky", "hi")
        time.sleep(0.3)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.store.for_user("alice"), [SUB])

    def test_keys_survive_a_restart(self) -> None:
        first = self._sender()
        first.keys("alice")  # generates the file
        second = self._sender()
        self.assertEqual(second.keys("alice"), first.keys("alice"))


if __name__ == "__main__":
    unittest.main()