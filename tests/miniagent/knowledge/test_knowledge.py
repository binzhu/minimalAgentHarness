"""Knowledge store, extraction parser, scheduling and backfill (no model)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from miniagent.agent.archive import Archive
from miniagent.agent.app import extract_provider_factory
from miniagent.config import (
    ConfigError, EmbedSettings, KnowledgeSettings, load_server_config,
)
from miniagent.knowledge.checkpoint import CheckpointStore
from miniagent.knowledge.embed import EmbeddingClient, EmbedError, cosine
from miniagent.knowledge.extract import parse_candidates, should_extract
from miniagent.knowledge.history import batches, message_key, messages_after
from miniagent.knowledge.prompt import (
    build_injection, compose_live, hybrid_rank, rank,
)
from miniagent.knowledge.service import KnowledgeService, backfill
from miniagent.knowledge.store import HOT_MAX_CHARS, KnowledgeStore
from miniagent.knowledge.vectors import VectorStore
from miniagent.server.conversation import FileTranscriptStore
from miniagent.server.knowledge_catchup import KnowledgeCatchup
from miniagent.server.knowledge_history import read_chat_history
from miniagent.server.userdata import UserData


class FakeProvider:
    def __init__(self, content: str):
        self.content = content
        self.calls: list[dict] = []

    def complete(self, messages, tools=None, **kwargs):
        self.calls.append({"messages": messages, "tools": tools, **kwargs})
        return SimpleNamespace(content=self.content)


class BrokenProvider:
    def complete(self, messages, tools=None, **kwargs):
        raise RuntimeError("model is down")


def reply(*entries: dict) -> str:
    return json.dumps(list(entries))


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "knowledge"
        self.store = KnowledgeStore(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_write_upsert_reinforce_and_supersede(self):
        first, action = self.store.write(
            "fact", "User's GPU is an RX 6800 with 16 GB VRAM.",
            topic="hardware", key="hardware.gpu", chat_id="binzhu",
            source="tool", explicit=True,
        )
        self.assertEqual(action, "new")
        self.assertEqual(first["id"], "k-0001")
        self.assertEqual(first["key"], "hardware.gpu")

        second, action = self.store.write(
            "fact", "User's GPU is an RX 6800 with 16 GB VRAM.",
            topic="hardware", key="hardware.gpu", chat_id="binzhu/3f9a",
        )
        self.assertEqual(action, "reinforced")
        self.assertEqual(second["id"], "k-0002")
        self.assertEqual(second["reinforcements"], 2)
        self.assertTrue(second["explicit"])
        old = self.store.get("k-0001")
        self.assertFalse(old["active"])
        self.assertEqual(old["superseded_by"], "k-0002")
        self.assertEqual(len(self.store.entries()), 1)

        third, action = self.store.write(
            "fact", "User's GPU is an RX 9070 with 16 GB VRAM.",
            topic="hardware", key="hardware.gpu",
        )
        self.assertEqual(action, "superseded")
        self.assertEqual(third["reinforcements"], 1)
        self.assertEqual(self.store.entries()[0]["text"],
                         "User's GPU is an RX 9070 with 16 GB VRAM.")
        self.assertEqual(self.store.entries()[0]["id"], "k-0003")

    def test_similar_text_without_key_dedupes(self):
        self.store.write("preference", "User prefers concise answers.",
                         topic="style", chat_id="binzhu")
        entry, action = self.store.write(
            "preference", "User prefers concise answers",
            topic="style", chat_id="binzhu",
        )
        self.assertEqual(action, "reinforced")
        self.assertEqual(entry["reinforcements"], 2)
        self.assertEqual(len(self.store.entries()), 1)

    def test_index_rebuilds_from_raw_log_and_tolerates_bad_line(self):
        self.store.write("fact", "Deception Pass caps some loops at 25 ft.",
                         topic="places", key="places.deception", chat_id="binzhu")
        self.store.write("fact", "Deception Pass caps some loops at 25 ft.",
                         topic="places", key="places.deception", chat_id="binzhu")
        with open(self.store.entries_path, "a", encoding="utf-8") as handle:
            handle.write("not-json-at-all\n")
        self.store.index_path.unlink()
        entries = self.store.entries(active_only=False)
        self.assertEqual(len(entries), 2)
        active = self.store.entries()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["id"], "k-0002")
        self.assertEqual(active[0]["reinforcements"], 2)
        self.assertTrue(self.store.index_path.exists())

    def test_search_filters_and_records_use(self):
        self.store.write("fact", "User's GPU is an RX 6800 with 16 GB VRAM.",
                         topic="hardware", key="hardware.gpu")
        self.store.write("decision", "Beebe Bridge books on a nine-month window.",
                         topic="books", key="books.beebe")
        hits = self.store.search("gpu")
        self.assertEqual([entry["id"] for entry in hits], ["k-0001"])
        self.assertEqual(self.store.search("beebe", topic="books")[0]["id"], "k-0002")
        self.assertEqual(self.store.search("beebe", kind="fact"), [])
        self.store.record_use(["k-0001"])
        self.assertIsNotNone(self.store.get("k-0001")["last_used"])

    def test_hot_promotion_cap_and_pins(self):
        self.store.write("fact", "Single mention stays cold.",
                         topic="misc", key="misc.one")
        self.assertEqual(self.store.hot_lines(), [])
        self.store.write("preference", "User likes short answers.",
                         topic="style", key="style.short")
        self.assertIn("[k-0002]", "\n".join(self.store.hot_lines()))

        text = self.store.hot_path.read_text(encoding="utf-8")
        self.store.hot_path.write_text(
            text + "\n# Pinned\n- Never share the API key.\n", encoding="utf-8")
        self.store.rebuild_hot()
        hot = self.store.hot_lines()
        self.assertIn("- Never share the API key.", hot)
        self.assertTrue(any("User likes short answers." in line for line in hot))

        for index in range(40):
            self.store.write(
                "decision",
                f"Long decision number {index} " + "x" * 120,
                topic="many", key=f"many.decision.{index}", explicit=True,
            )
        bullets = "\n".join(self.store.hot_lines())
        self.assertLessEqual(
            len(bullets.replace("- Never share the API key.", "")),
            HOT_MAX_CHARS + 50,
        )

    def test_invalid_write_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.write("nope", "some text")
        with self.assertRaises(ValueError):
            self.store.write("fact", "   ")


class ExtractTests(unittest.TestCase):
    def test_parse_fenced_array_and_validate(self):
        raw = ("Here you go:\n```json\n" + reply(
            {"kind": "fact", "topic": "hardware", "text": "GPU has 16 GB VRAM."},
            {"kind": "bogus", "topic": "x", "text": "ignored"},
            {"kind": "fact", "topic": "hardware", "text": "GPU has 16 GB VRAM."},
        ) + "\n```")
        parsed = parse_candidates(raw, max_entries=5)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["text"], "GPU has 16 GB VRAM.")

    def test_parse_prose_wrapped_array_and_cap(self):
        raw = "Sure: " + reply(
            {"kind": "fact", "topic": "a", "text": "Fact one."},
            {"kind": "decision", "topic": "b", "text": "Fact two."},
        ) + " done"
        self.assertEqual(len(parse_candidates(raw, max_entries=1)), 1)
        self.assertEqual(parse_candidates("nothing here", max_entries=5), [])

    def test_should_extract_gate(self):
        def turn(text: str) -> list[dict]:
            return [{"role": "user", "content": text},
                    {"role": "assistant", "content": "ok"}]

        self.assertTrue(should_extract(turn("Remember my GPU has 16 GB VRAM")))
        self.assertTrue(should_extract(turn("My GPU is an RX 6800")))
        self.assertTrue(should_extract(turn("Actually it caps at 25 ft")))
        self.assertTrue(should_extract(turn("The window is nine months")))
        self.assertFalse(should_extract(turn("ok")))
        self.assertFalse(should_extract(turn("What is the weather today?")))


class PromptTests(unittest.TestCase):
    def test_build_injection_and_cap(self):
        entry = {"id": "k-0001", "kind": "fact", "topic": "hardware",
                 "text": "User's GPU is an RX 6800 with 16 GB VRAM."}
        hot = ["- [k-0002] User likes concise answers."]
        text = build_injection(hot, [entry])
        self.assertIn("Always-on notes:", text)
        self.assertIn("[k-0001]", text)
        self.assertEqual(build_injection([], []), None)
        capped = build_injection(hot, [dict(entry, text="word " * 1000)],
                                 max_chars=120)
        self.assertTrue(capped is None or len(capped) <= 120)
        capped = build_injection(hot, [dict(entry, text="word " * 1000)],
                                 max_chars=240)
        self.assertTrue(capped is not None and len(capped) <= 240)
        self.assertEqual(compose_live("date: today", None), "date: today")
        self.assertEqual(compose_live(None, "x"), "x")
        self.assertIn("\n\n", compose_live("date", "memory"))

    def test_rank_prefers_meta_match(self):
        entries = [
            {"id": "k-1", "active": True, "topic": "hardware",
             "key": "hardware.gpu",
             "text": "Graphics card has 16 GB VRAM."},
            {"id": "k-2", "active": True, "topic": "style",
             "text": "User likes short answers."},
        ]
        hits = rank(entries, "gpu", limit=2)
        self.assertEqual([entry["id"] for entry in hits], ["k-1"])
        self.assertEqual(rank(entries, "", limit=2), [])


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = KnowledgeStore(self.root / "knowledge")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tools_and_injection(self):
        provider = FakeProvider("[]")
        service = KnowledgeService(self.store, provider, "binzhu")
        message = service.write_command(
            "fact", "hardware", "User's GPU is an RX 6800 with 16 GB VRAM.",
            key="hardware.gpu", value="RX 6800", unit=None, as_of=None)
        self.assertIn("new: [k-0001]", message)
        found = service.search_command("gpu")
        self.assertIn("chat=binzhu", found)
        self.assertIn("source=tool", found)
        self.assertIn("No matching", service.search_command("nonexistentword"))
        with self.assertRaises(ValueError):
            service.write_command("bogus", "x", "text")
        with self.assertRaises(ValueError):
            service.search_command(" ")

        agent = SimpleNamespace(messages=[
            {"role": "user", "content": "What was my GPU again?"},
            {"role": "assistant", "content": "Let me check."},
        ])
        service.agent = agent
        block = service.injection()
        self.assertIn("[k-0001]", block)
        self.assertIn("memory", block)

    def test_extract_chat_advances_checkpoint(self):
        messages = [
            {"role": "user", "content": "Remember my GPU is an RX 6800.",
             "time": 100.0},
            {"role": "assistant", "content": "Noted.", "time": 101.0},
        ]
        provider = FakeProvider(reply({
            "kind": "fact", "topic": "hardware", "key": "hardware.gpu",
            "text": "User's GPU is an RX 6800 with 16 GB VRAM."}))
        checkpoints = CheckpointStore(self.root / "knowledge")
        service = KnowledgeService(
            self.store, provider, "binzhu",
            history=lambda: list(messages), checkpoints=checkpoints)

        stats = service.extract_chat(source="idle")
        self.assertEqual(stats["status"], "ok")
        self.assertEqual(stats["batches"], 1)
        self.assertEqual(stats["written"], 1)
        entry = self.store.entries()[0]
        self.assertEqual(entry["source"], "idle")
        self.assertEqual(entry["chat_id"], "binzhu")
        self.assertIsNone(entry["from_seg"])
        self.assertEqual(checkpoints.get("binzhu")["hash"],
                         message_key(messages[-1]))

        provider.calls.clear()
        again = service.extract_chat(source="idle")
        self.assertEqual(again["status"], "empty")
        self.assertEqual(provider.calls, [])

    def test_extract_chat_advances_on_empty_and_retains_on_failure(self):
        messages = [{"role": "user", "content": "ok", "time": 1.0}]
        checkpoints = CheckpointStore(self.root / "knowledge")
        provider = FakeProvider("[]")
        service = KnowledgeService(
            self.store, provider, "binzhu",
            history=lambda: list(messages), checkpoints=checkpoints)
        service.extract_chat(source="daily")
        self.assertEqual(checkpoints.get("binzhu")["hash"],
                         message_key(messages[-1]))
        self.assertEqual(self.store.entries(), [])

        first = {"role": "user", "content": "My GPU is an RX 6800.",
                 "time": 100.0}
        second = {"role": "assistant", "content": "Noted.", "time": 101.0}
        broken = BrokenProvider()
        failure_cps = CheckpointStore(self.root / "knowledge2")
        failing = KnowledgeService(
            KnowledgeStore(self.root / "knowledge2"), broken, "binzhu",
            history=lambda: [first, second], checkpoints=failure_cps)
        stats = failing.extract_chat(source="startup")
        self.assertEqual(stats["status"], "failed")
        self.assertIsNone(failure_cps.get("binzhu"))

    def test_inject_and_enabled_switches(self):
        provider = FakeProvider("[]")
        disabled = KnowledgeService(
            self.store, provider, "binzhu",
            settings=KnowledgeSettings(enabled=False))
        self.assertIsNone(disabled.injection())
        self.assertEqual(disabled.extract_chat()["status"], "disabled")
        no_inject = KnowledgeService(
            self.store, provider, "binzhu",
            settings=KnowledgeSettings(inject=False))
        self.assertIsNone(no_inject.injection())

    def test_backfill_reads_summaries_and_skips_done(self):
        memory = self.root / "user" / "memory"
        (memory / "summaries").mkdir(parents=True)
        (memory / "summaries" / "0001.md").write_text(
            "User has an RX 6800 with 16 GB VRAM.", encoding="utf-8")
        provider = FakeProvider(reply({
            "kind": "fact", "topic": "hardware", "key": "hardware.gpu",
            "text": "User's GPU is an RX 6800 with 16 GB VRAM."}))
        stats = backfill(self.root / "user", "user", provider)
        self.assertEqual(stats["written"], 1)
        entries = KnowledgeStore(memory / "knowledge").entries()
        self.assertEqual(entries[0]["source"], "summary")
        self.assertEqual(entries[0]["from_seg"], 1)
        self.assertEqual(entries[0]["chat_id"], "user")
        again = backfill(self.root / "user", "user", provider)
        self.assertEqual(again["skipped"], 1)
        self.assertEqual(again["written"], 0)


class HistoryTests(unittest.TestCase):
    def test_checkpoint_slicing_and_oldest_first_batches(self):
        messages = [
            {"role": "user", "content": "one", "time": 1.0},
            {"role": "assistant", "content": "two", "time": 2.0},
            {"role": "user", "content": "three", "time": 3.0},
        ]
        checkpoint = {"hash": message_key(messages[1]), "time": 2.0}
        self.assertEqual(messages_after(messages, checkpoint), [messages[2]])
        self.assertEqual(messages_after(messages, None), messages)
        self.assertEqual(
            messages_after(messages, {"hash": "gone", "time": 2.0}),
            [messages[2]],
        )

        big = [{"role": "user", "content": "x" * 2000, "time": float(i)}
               for i in range(3)]
        chunks = batches(big, max_chars=100)
        self.assertEqual(len(chunks), 3)
        self.assertEqual(chunks[0][0]["time"], 0.0)
        self.assertEqual(chunks[-1][0]["time"], 2.0)

    def test_history_reader_dedupes_archive_and_live_transcript(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "users"
        userdata = UserData(root)
        chat_id = "user/abc"
        first = {"role": "user", "content": "My GPU is an RX 6800.",
                 "time": 100.0}
        answer = {"role": "assistant", "content": "Noted.", "time": 101.0}
        later = {"role": "user", "content": "It has 16 GB.", "time": 102.0}
        reply_message = {"role": "assistant", "content": "Good.", "time": 103.0}

        archive = Archive(userdata.memory(chat_id))
        archive.write_segment([first, answer])
        FileTranscriptStore(userdata.transcripts("user")).save(
            chat_id, [first, answer, later, reply_message], seal=2, base_seq=1)

        history = read_chat_history(userdata, chat_id)
        self.assertEqual([message["time"] for message in history],
                         [100.0, 101.0, 102.0, 103.0])


class CatchupTests(unittest.TestCase):
    def test_startup_catchup_extracts_and_checkpoints(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "users"
        userdata = UserData(root)
        chat_id = "user/abc"
        messages = [
            {"role": "user", "content": "Remember my GPU is an RX 6800.",
             "time": 100.0},
            {"role": "assistant", "content": "Noted.", "time": 101.0},
        ]
        FileTranscriptStore(userdata.transcripts("user")).save(
            chat_id, messages, seal=0, base_seq=None)
        provider = FakeProvider(reply({
            "kind": "fact", "topic": "hardware", "key": "hardware.gpu",
            "text": "User's GPU is an RX 6800 with 16 GB VRAM."}))
        worker = KnowledgeCatchup(
            userdata=userdata,
            chats_index=SimpleNamespace(all_live=lambda: [{"id": chat_id}]),
            chats=SimpleNamespace(peek=lambda _chat_id: None),
            provider_factory=lambda: provider,
            settings=KnowledgeSettings(),
            state_path=Path(tmp.name) / "state.json",
        )
        worker._catch_up("startup")
        entries = KnowledgeStore(userdata.knowledge("user")).entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "startup")
        checkpoint = CheckpointStore(userdata.knowledge("user")).get(chat_id)
        self.assertEqual(checkpoint["hash"], message_key(messages[-1]))

        provider.calls.clear()
        worker._catch_up("daily")
        self.assertEqual(provider.calls, [])


class EmbedTests(unittest.TestCase):
    def test_cosine_and_hybrid_rank(self):
        self.assertAlmostEqual(cosine([1.0, 0.0], [1.0, 0.0]), 1.0)
        self.assertAlmostEqual(cosine([1.0, 0.0], [0.0, 1.0]), 0.0)
        entries = [
            {"id": "k-1", "active": True, "topic": "hardware",
             "text": "Graphics card has 16 GB VRAM."},
            {"id": "k-2", "active": True, "topic": "family",
             "text": "User has a wife and a son."},
        ]
        # Semantic-only match clears the threshold; a weak one does not.
        hits = hybrid_rank(entries, "gpu", {"k-2": 0.8}, limit=2)
        self.assertEqual([entry["id"] for entry in hits], ["k-2"])
        weak = hybrid_rank(entries, "gpu", {"k-2": 0.3}, limit=2)
        self.assertEqual(weak, [])
        self.assertEqual(hybrid_rank(entries, "", {}, limit=2), [])

    def test_vector_cache_embeds_missing_and_handles_failure(self):
        class FakeClient:
            model = "fake"
            calls = 0

            def embed(self, texts):
                FakeClient.calls += 1
                return [[1.0 if "gpu" in text.lower() else 0.0, 1.0]
                        for text in texts]

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "knowledge"
        store = KnowledgeStore(root)
        store.write("fact", "User's GPU is an RX 6800.", topic="hardware")
        store.write("fact", "User has a wife.", topic="family")
        vectors = VectorStore(root)
        client = FakeClient()
        cache = vectors.ensure(store.entries(), client)
        self.assertEqual(len(cache), 2)
        self.assertEqual(FakeClient.calls, 1)
        vectors.ensure(store.entries(), client)
        self.assertEqual(FakeClient.calls, 1)  # cached, no second call

        class BrokenClient:
            model = "fake"

            def embed(self, texts):
                raise EmbedError("down")

        store.write("fact", "New entry after breakage.", topic="misc")
        cache = vectors.ensure(store.entries(), BrokenClient())
        self.assertEqual(len(cache), 2)  # old vectors kept, keyword fallback

    def test_embed_config_validation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "server.json"
        path.write_text(json.dumps({"knowledge": {"embed": {
            "enabled": True, "base_url": "http://host:11434/v1",
            "model": "nomic-embed-text"}}}), encoding="utf-8")
        settings = load_server_config(path).knowledge
        self.assertTrue(settings.embed.enabled)
        self.assertEqual(settings.embed.model, "nomic-embed-text")
        self.assertIsInstance(EmbedSettings(), EmbedSettings)

        for block in ({"embed": {"enabled": True}},
                      {"embed": {"enabled": "yes"}},
                      {"embed": {"bogus": 1}}):
            path.write_text(json.dumps({"knowledge": block}),
                            encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_server_config(path)


class ConfigTests(unittest.TestCase):
    def test_knowledge_settings_and_validation(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "server.json"
        path.write_text(json.dumps({"knowledge": {
            "enabled": True, "inject": False, "idle_minutes": 0,
            "startup_catchup": False, "daily_at": "",
        }}), encoding="utf-8")
        settings = load_server_config(path).knowledge
        self.assertTrue(settings.enabled)
        self.assertFalse(settings.inject)
        self.assertEqual(settings.idle_minutes, 0)
        self.assertFalse(settings.startup_catchup)
        self.assertEqual(settings.daily_at, "")

        for block in ({"idle_minutes": True}, {"daily_at": "3am"},
                      {"enabled": "yes"}):
            path.write_text(json.dumps({"knowledge": block}),
                            encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_server_config(path)

    def test_extract_provider_config(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "server.json"
        path.write_text(json.dumps({
            "provider": {
                "main": "strata",
                "strata": {"base_url": "http://main/v1",
                           "model": "big"},
                "ollama": {"base_url": "http://small:11434/v1",
                           "model": "small"},
            },
            "knowledge": {"extract": {
                "provider": "ollama", "model": "tiny"}},
        }), encoding="utf-8")
        config = load_server_config(path)
        self.assertTrue(config.knowledge.extract.configured)
        provider = extract_provider_factory(config)()
        self.assertEqual(provider.base_url, "http://small:11434/v1")
        self.assertEqual(provider.model, "tiny")
        self.assertFalse(provider.stream)

        path.write_text(json.dumps({"knowledge": {"extract": {}}}),
                        encoding="utf-8")
        self.assertFalse(load_server_config(path).knowledge.extract.configured)

        for extract in ({"provider": "nope"},
                        {"provider": "opencode"},
                        {"bogus": 1}):
            path.write_text(json.dumps({"knowledge": {"extract": extract}}),
                            encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_server_config(path)


if __name__ == "__main__":
    unittest.main()
