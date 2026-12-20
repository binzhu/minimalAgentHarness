"""Shared group knowledge: config, routing, injection and search (no model)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from miniagent.config import (
    ConfigError, GroupSettings, KnowledgeSettings, load_server_config,
)
from miniagent.knowledge.service import KnowledgeService
from miniagent.knowledge.scopes import groups_for, resolve_group
from miniagent.knowledge.store import KnowledgeStore
from miniagent.server.userdata import UserData


class FakeProvider:
    def __init__(self, content: str):
        self.content = content
        self.calls: list[dict] = []

    def complete(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        return SimpleNamespace(content=self.content)


class GroupConfigTests(unittest.TestCase):
    def test_groups_parse_and_validate(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "server.json"
        path.write_text(json.dumps({"knowledge": {
            "groups": [
                {"name": "sbhome", "type": "family",
                 "users": ["alice", "bob", "alice"]},
                {"name": "Book Club", "users": ["alice", "carol"]},
            ],
        }}), encoding="utf-8")
        settings = load_server_config(path).knowledge
        self.assertEqual(settings.groups, (
            GroupSettings(name="sbhome", type="family",
                          users=("alice", "bob"), key="sbhome"),
            GroupSettings(name="Book Club", users=("alice", "carol"),
                          key="book-club"),
        ))
        self.assertEqual(settings.groups[0].label, "sbhome (family)")
        self.assertEqual(resolve_group("book club", settings.groups),
                         settings.groups[1])
        self.assertEqual(resolve_group("book-club", settings.groups),
                         settings.groups[1])

        for block in (
            {"groups": {"family": ["alice"]}},
            {"groups": [{"name": "family", "users": []}]},
            {"groups": [{"name": "family", "users": "alice"}]},
            {"groups": [{"name": "family", "users": ["Bad User"]}]},
            {"groups": [{"name": "", "users": ["alice"]}]},
            {"groups": [{"name": "family", "users": ["alice"],
                        "extra": 1}]},
            {"groups": [
                {"name": "SB Home", "users": ["alice"]},
                {"name": "sb-home", "users": ["bob"]},
            ]},
        ):
            path.write_text(json.dumps({"knowledge": block}),
                            encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_server_config(path)

    def test_groups_for_membership_and_store_path(self):
        groups = (
            GroupSettings(name="Home", type="family",
                          users=("alice", "bob"), key="home"),
            GroupSettings(name="Friends", users=("bob",), key="friends"),
        )
        alice = groups_for("alice", groups)
        self.assertEqual(tuple(group.key for group in alice), ("home",))
        bob = groups_for("bob", groups)
        self.assertEqual(tuple(group.key for group in bob), ("friends", "home"))
        self.assertEqual(groups_for("carol", groups), ())
        self.assertEqual(groups_for("alice", ()), ())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        userdata = UserData(Path(tmp.name) / "users")
        self.assertEqual(userdata.group_knowledge("family"),
                         Path(tmp.name) / "groups" / "family" / "knowledge")
        self.assertEqual(userdata.group_documents("family"),
                         Path(tmp.name) / "groups" / "family" / "documents")
        with self.assertRaises(ValueError):
            userdata.group_knowledge("../escape")


class GroupServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = KnowledgeStore(self.root / "alice" / "knowledge")
        self.family = KnowledgeStore(self.root / "family" / "knowledge")
        self.other = KnowledgeStore(self.root / "friends" / "knowledge")

    def tearDown(self):
        self.tmp.cleanup()

    def service(self, *, bob: bool = False) -> KnowledgeService:
        groups = {"family": self.family}
        if bob:
            groups["friends"] = self.other
        return KnowledgeService(self.store, FakeProvider("[]"), "alice",
                                group_stores=groups)

    def test_write_json_tag_routes_to_group_store(self):
        service = self.service()
        personal = service.write_command(
            "fact", "hardware", "Alice's laptop is a Framework 13.")
        self.assertIn("new: [k-0001]", personal)
        self.assertEqual(service.store.entries()[0].get("group"), None)

        shared = service.write_command(
            "fact", "home", "The family Wi-Fi password rotates each month.",
            group="family")
        self.assertIn("shared: family", shared)
        self.assertEqual(len(self.store.entries()), 1)
        self.assertEqual(len(self.family.entries()), 1)
        entry = self.family.entries()[0]
        self.assertEqual(entry["group"], "family")
        self.assertEqual(entry["id"], "k-0001")

        with self.assertRaises(ValueError):
            service.write_command("fact", "home", "Not ours.", group="friends")

    def test_arbitrary_display_name_resolves_to_group_key(self):
        shared = KnowledgeStore(self.root / "sb-home" / "knowledge")
        settings = KnowledgeSettings(groups=(GroupSettings(
            name="SB Home", type="family", users=("alice", "bob"),
            key="sb-home"),))
        service = KnowledgeService(
            self.store, FakeProvider("[]"), "alice", settings=settings,
            group_stores={"sb-home": shared})
        result = service.write_command(
            "fact", "home", "The side gate is locked at night.",
            group="SB Home")
        self.assertIn("shared: sb-home", result)
        self.assertEqual(len(shared.entries()), 1)
        service.agent = SimpleNamespace(messages=[
            {"role": "user", "content": "side gate"}])
        self.assertIn("[sb-home/k-0001]", service.injection())
        found = service.search_command("side gate")
        self.assertIn("group=sb-home", found)

    def test_injection_and_search_include_only_member_groups(self):
        alice = self.service()
        alice.write_command("preference", "style", "Alice likes short answers.")
        alice.write_command("fact", "home", "Family dinner is at 18:30 on Sunday.",
                            group="family")
        self.family.write("fact", "The family dog is a corgi.",
                          topic="pets", group="family")
        self.other.write("fact", "Bob's club meets on Tuesday.",
                         topic="club", group="friends", explicit=True)

        alice.agent = SimpleNamespace(messages=[
            {"role": "user", "content": "When is family dinner and the dog?"}])
        block = alice.injection()
        self.assertIn("Alice likes short answers.", block)
        self.assertIn("Family dinner is at 18:30", block)
        self.assertIn("[family/k-0001]", block)
        self.assertIn("The family dog is a corgi.", block)
        self.assertIn("shared: family", block)
        self.assertNotIn("Bob's club", block)

        found = alice.search_command("family dinner")
        self.assertIn("group=family", found)
        self.assertIn("[family/k-0001]", found)
        self.assertIsNotNone(self.family.entries()[0].get("last_used"))

        bob = KnowledgeService(
            KnowledgeStore(self.root / "bob" / "knowledge"),
            FakeProvider("[]"), "bob",
            group_stores={"friends": self.other})
        bob.agent = SimpleNamespace(messages=[
            {"role": "user", "content": "club meeting"}])
        bob_block = bob.injection()
        self.assertIn("Bob's club meets", bob_block)
        self.assertNotIn("Family dinner", bob_block)

        unknown = alice.search_command("nonexistentword")
        self.assertIn("No matching", unknown)

    def test_extraction_routes_candidate_group_and_ignores_unknown(self):
        messages = [{"role": "user", "content": "We decided the family car is a Volvo.",
                     "time": 100.0}]
        candidate = [
            {"kind": "decision", "topic": "cars", "group": "family",
             "text": "The family car is a Volvo."},
            {"kind": "fact", "topic": "cars", "group": "strangers",
             "text": "The car is parked in garage B."},
        ]
        provider = FakeProvider(json.dumps(candidate))
        service = self.service()
        service.provider = provider
        service.history = lambda: list(messages)
        stats = service.extract_chat(source="idle")
        self.assertEqual(stats["written"], 2)
        self.assertEqual(len(self.family.entries()), 1)
        self.assertEqual(self.family.entries()[0]["text"],
                         "The family car is a Volvo.")
        self.assertEqual(len(self.store.entries()), 1)
        self.assertEqual(self.store.entries()[0]["text"],
                         "The car is parked in garage B.")
        self.assertEqual(self.store.entries()[0].get("group"), None)
        system = provider.calls[0]["messages"][0]["content"]
        self.assertIn("family", system)

    def test_unknown_group_and_verify_keep_personal_or_group_tag(self):
        entry, _ = self.family.write("fact", "Dinner is at 18:30.",
                                     topic="home", key="home.dinner",
                                     group="family", now=1000.0)
        provider = FakeProvider(json.dumps({
            "verdict": "contradicted", "kind": "fact", "topic": "home",
            "text": "Dinner is at 19:00."}))
        messages = [{"role": "user", "content": "Dinner moved to 19:00.",
                     "time": 2000.0}]
        from miniagent.knowledge.verify import verify_store
        stats = verify_store(self.family, provider, messages)
        self.assertEqual(stats["updated"], 1)
        active = self.family.entries()
        self.assertEqual(active[0]["text"], "Dinner is at 19:00.")
        self.assertEqual(active[0]["group"], "family")


if __name__ == "__main__":
    unittest.main()
