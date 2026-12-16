"""Chat index adoption for knowledge catch-up (no model, no HTTP)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
