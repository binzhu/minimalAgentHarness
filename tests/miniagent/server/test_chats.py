"""Chat index adoption for knowledge catch-up (no model, no HTTP)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from miniagent.knowledge.checkpoint import CheckpointStore
from miniagent.server.chat_cleanup import cleanup_deleted_chats
from miniagent.server.chats import ChatIndex
from miniagent.server.conversation import FileTranscriptStore
from miniagent.server.userdata import UserData


class AllLiveTests(unittest.TestCase):
    def test_adopts_legacy_transcript_and_skips_empty_folder(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "users"
        userdata = UserData(root)
        FileTranscriptStore(userdata.transcripts("user")).save(
            "user", [{"role": "user", "content": "Hi."}], seal=0)
        (root / "ghost").mkdir(parents=True)

        def legacy(user_id: str) -> bool:
            store = FileTranscriptStore(userdata.transcripts(user_id))
            return store.load_state(user_id) is not None

        index = ChatIndex(root, legacy=legacy)
        self.assertEqual([entry["id"] for entry in index.all_live()], ["user"])
        self.assertFalse((root / "ghost" / "chats.json").exists())
        self.assertTrue((root / "user" / "chats.json").exists())

        # A second pass reads the new entry, it does not adopt it again.
        self.assertEqual([entry["id"] for entry in index.all_live()], ["user"])


class DeletedChatCleanupTests(unittest.TestCase):
    def test_deleted_chat_is_extracted_then_cleaned_up(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "users"
        userdata = UserData(root)
        index = ChatIndex(root)
        index.create("user", chat_id="user", main=True)
        side = index.create("user")
        chat_id = side["id"]
        store = FileTranscriptStore(userdata.transcripts("user"))
        store.save(chat_id, [{"role": "user", "content": "Hi."}], seal=0)
        (userdata.uploads(chat_id) / "a.txt").parent.mkdir(
            parents=True, exist_ok=True)
        (userdata.uploads(chat_id) / "a.txt").write_text("x", encoding="utf-8")
        (userdata.memory(chat_id) / "archive").mkdir(parents=True,
                                                     exist_ok=True)
        CheckpointStore(userdata.knowledge("user")).set(
            chat_id, {"role": "user", "content": "Hi.", "time": 1.0})

        self.assertTrue(index.remove("user", chat_id))
        self.assertEqual([e["id"] for e in index.all_extractable()],
                         ["user", chat_id])
        self.assertEqual(index.deleted_extracted(), [])

        self.assertTrue(index.mark_extracted(chat_id))
        self.assertEqual([e["id"] for e in index.all_extractable()], ["user"])
        self.assertEqual([e["id"] for e in index.deleted_extracted()],
                         [chat_id])

        stats = cleanup_deleted_chats(userdata, index)
        self.assertEqual(stats, {"chats": 1, "paths": 3, "failed": 0})
        self.assertFalse(store.path(chat_id).exists())
        self.assertFalse(userdata.uploads(chat_id).exists())
        self.assertFalse(userdata.memory(chat_id).exists())
        self.assertIsNone(
            CheckpointStore(userdata.knowledge("user")).get(chat_id))
        self.assertIsNone(index.get("user", chat_id))
        self.assertEqual(index.deleted_extracted(), [])
        self.assertEqual([e["id"] for e in index.all_live()], ["user"])

    def test_seen_entry_without_extracted_flag_is_kept_for_extraction(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name) / "users"
        index = ChatIndex(root)
        index.create("user", chat_id="user", main=True)
        side = index.create("user")
        index.remove("user", side["id"])

        reloaded = ChatIndex(root)
        entry = reloaded.get("user", side["id"])
        self.assertIsNone(entry)
        self.assertIn(side["id"],
                      [e["id"] for e in reloaded.all_extractable()])


if __name__ == "__main__":
    unittest.main()
