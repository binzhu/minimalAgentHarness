"""Tests for per-user tool scope: path jail and bwrap sandbox."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from miniagent.agent.scope import apply_user_scope, scoped_roots
from miniagent.agent.sandbox import SandboxError, bwrap_path, sandbox_argv
from miniagent.agent.tools import build_toolbox
from miniagent.agent.trash import move_to_trash
from miniagent.config import GroupSettings

TOOLS = frozenset({
    "list_dir", "read_file", "write_file", "delete_file", "run_python",
    "run_terminal_command",
})

FAMILY = GroupSettings(name="Family", type="family",
                       users=("alice", "carol"), key="family")


class ScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(tempfile.mkdtemp())
        (self.workspace / "users" / "bob" / "documents").mkdir(parents=True)
        (self.workspace / "users" / "bob" / "documents" / "secret.txt").write_text(
            "bob only", encoding="utf-8")
        (self.workspace / "config").mkdir()
        (self.workspace / "config" / "users.json").write_text(
            '{"users": []}', encoding="utf-8")
        self.alice = self.workspace / "users" / "alice"
        (self.alice / "memory").mkdir(parents=True)
        (self.alice / "memory" / "knowledge.md").write_text(
            "private memory", encoding="utf-8")

    def make_box(self, admin: bool = False, groups=()):
        box = build_toolbox(self.workspace, agent_tools=TOOLS)
        apply_user_scope(box, self.workspace, "alice", admin, groups)
        return box

    def call(self, box, name: str, **args) -> str:
        return box.call(name, json.dumps(args))

    def test_normal_user_writes_only_own_folders(self) -> None:
        box = self.make_box()
        out = self.call(box, "write_file",
                        path="/users/alice/documents/plan.md", content="hello")
        self.assertIn("/users/alice/documents/plan.md", out)
        self.assertTrue((self.alice / "documents" / "plan.md").is_file())
        self.assertIn("hello", self.call(
            box, "read_file", path="/users/alice/documents/plan.md"))

        for blocked in ("users/bob/documents/secret.txt",
                        "config/users.json",
                        "users/alice/memory/knowledge.md",
                        "../outside.txt"):
            out = self.call(box, "read_file", path=blocked)
            self.assertTrue(out.startswith("ERROR: path is outside"),
                            (blocked, out))

    def test_user_prompt_file_is_writable_but_memory_is_not(self) -> None:
        box = self.make_box()
        out = self.call(box, "write_file",
                        path="users/alice/user_prompt.md",
                        content="- Be concise.\n")
        self.assertIn("users/alice/user_prompt.md", out)
        self.assertEqual(
            (self.alice / "user_prompt.md").read_text(encoding="utf-8"),
            "- Be concise.\n")
        self.assertIn("Be concise", self.call(
            box, "read_file", path="users/alice/user_prompt.md"))
        for blocked in ("users/bob/user_prompt.md",
                        "users/alice/memory/knowledge.md"):
            out = self.call(box, "read_file", path=blocked)
            self.assertTrue(out.startswith("ERROR: path is outside"),
                            (blocked, out))

    def test_symlink_escape_is_blocked(self) -> None:
        box = self.make_box()
        link = self.alice / "documents" / "escape.txt"
        link.symlink_to(self.workspace / "config" / "users.json")
        out = self.call(box, "read_file",
                        path="users/alice/documents/escape.txt")
        self.assertTrue(out.startswith("ERROR: path is outside"), out)

    def test_admin_keeps_full_workspace(self) -> None:
        box = self.make_box(admin=True)
        self.assertIsNone(box.allowed_roots)
        out = self.call(box, "read_file", path="config/users.json")
        self.assertIn('{"users": []}', out)
        out = self.call(box, "read_file",
                        path="users/bob/documents/secret.txt")
        self.assertIn("bob only", out)

    def test_scoped_roots_create_expected_folders(self) -> None:
        roots = scoped_roots(self.workspace, "alice")
        names = [path.name for path in roots]
        self.assertEqual(names, ["documents", "pages", "uploads", "scratch",
                                 "notes"])
        self.assertTrue(all(path.is_dir() for path in roots))
        out = self.call(self.make_box(), "write_file",
                        path="agents/franky/notes/alice-preferences.md",
                        content="likes short answers")
        self.assertIn("agents/franky/notes/alice-preferences.md", out)
        self.assertTrue(
            (self.workspace / "agents" / "franky" / "notes"
             / "alice-preferences.md").is_file())

    def test_member_group_documents_are_in_scope(self) -> None:
        box = self.make_box(groups=(FAMILY,))
        out = self.call(box, "write_file",
                        path="groups/family/documents/plan.md", content="hi")
        self.assertIn("groups/family/documents/plan.md", out)
        self.assertTrue(
            (self.workspace / "groups" / "family" / "documents"
             / "plan.md").is_file())
        # A group alice is not in stays out of scope.
        out = self.call(box, "write_file",
                        path="groups/other/documents/x.md", content="no")
        self.assertTrue(out.startswith("ERROR: path is outside"), out)

    def test_delete_file_moves_item_to_trashcan(self) -> None:
        box = self.make_box(groups=(FAMILY,))
        self.call(box, "write_file", path="users/alice/documents/old.md",
                  content="keep me")
        out = self.call(box, "delete_file",
                        path="users/alice/documents/old.md")
        self.assertIn("trashcan/alice/", out)
        self.assertFalse((self.alice / "documents" / "old.md").exists())
        backups = list((self.workspace / "trashcan" / "alice")
                       .rglob("old.md"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "keep me")
        # Protected roots cannot be deleted.
        for path in ("users/alice/documents", "."):
            out = self.call(box, "delete_file", path=path)
            self.assertTrue(out.startswith("ERROR:"), (path, out))

    def test_move_to_trash_refuses_path_outside_workspace(self) -> None:
        with self.assertRaises(ValueError):
            move_to_trash(self.workspace, "alice", self.workspace.parent)

    def test_sandbox_rejects_root_outside_workspace(self) -> None:
        with self.assertRaises(SandboxError):
            sandbox_argv(["/bin/true"], workspace=self.workspace,
                         roots=[Path("/etc")])

    def test_terminal_and_python_are_sandboxed(self) -> None:
        box = self.make_box()
        out = self.call(box, "run_terminal_command",
                        command="cat users/bob/documents/secret.txt")
        if bwrap_path() is None:
            self.assertIn("bwrap", out)
            return
        self.assertIn("No such file", out)

        out = self.call(box, "run_terminal_command",
                        command="ls users/alice && touch users/alice/documents/a.txt")
        self.assertIn("documents", out)
        self.assertTrue((self.alice / "documents" / "a.txt").is_file())

        out = self.call(box, "run_python",
                        code="from pathlib import Path; "
                             "Path('users/alice/scratch/p.txt').write_text('ok'); "
                             "print(Path('users/alice/scratch/p.txt').read_text())")
        self.assertInclude(out, "exit code 0")
        self.assertIn("ok", out)
        self.assertTrue((self.alice / "scratch" / "p.txt").is_file())

    def assertInclude(self, text: str, part: str) -> None:
        self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
