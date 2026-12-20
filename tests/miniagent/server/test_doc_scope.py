"""/doc scope and links: whose documents folders are in scope.

`_doc_scope` decides which roots `/doc` serves. A signed-in user sees their
own `users/<id>/documents/` plus the `documents/` folders of every group
(`knowledge.groups`) whose `users` list includes them; operator and admin
sees everything, including groups they are not in. Shared group folders live
at the repo root under `groups/<key>/`, beside `users/`.

`/doc/u/...` maps to the signed-in user's documents and `/doc/g/<group>/...`
maps to that group's documents.

Run with the standard library runner (the project has no pytest):

    python3 -m unittest tests.miniagent.server.test_doc_scope -v
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from miniagent.config import GroupSettings
from miniagent.server.server import (
    PROJECTS_ROOT, _doc_scope, _resolve_alias_doc, _resolve_doc_path,
)
from miniagent.server.user_migration import migrate_legacy

# A group the tests use: "family" members alice and carol, not bob.
FAMILY = GroupSettings(name="Family", type="home",
                       users=("alice", "carol"), key="family")
# A second group bob alone belongs to.
BOBS = GroupSettings(name="Bob Club", type="",
                     users=("bob",), key="bobclub")


class DocScopeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.users_root = self.tmp / "users"
        self.groups_root = self.tmp / "groups"
        for user in ("alice", "bob", "carol"):
            (self.users_root / user / "documents").mkdir(parents=True)
        for group in ("family", "bobclub"):
            (self.groups_root / group / "documents").mkdir(parents=True)
        self.groups = (FAMILY, BOBS)

    # -- helpers ------------------------------------------------------------ #

    def roots_for(self, who: dict | None, groups=None) -> set[Path]:
        scope = _doc_scope(who, self.users_root,
                           self.groups if groups is None else groups)
        self.assertIsNotNone(scope)
        return {path.resolve() for path in scope}

    def alice(self) -> dict:
        return {"id": "alice", "kind": "user"}

    # -- tests -------------------------------------------------------------- #

    def test_member_reads_own_and_group_documents(self) -> None:
        """a. A group member's scope includes their own and group folders."""
        roots = self.roots_for(self.alice())
        self.assertIn((self.users_root / "alice" / "documents").resolve(),
                      roots)
        self.assertIn((self.groups_root / "family" / "documents").resolve(),
                      roots)

    def test_non_member_is_out_of_scope_for_group_documents(self) -> None:
        """b. A user outside a group gets no root covering its documents."""
        roots = self.roots_for({"id": "bob", "kind": "user"})
        family_docs = (self.groups_root / "family" / "documents").resolve()
        self.assertIn((self.users_root / "bob" / "documents").resolve(), roots)
        self.assertFalse(any(family_docs.is_relative_to(root)
                             for root in roots))
        # And the folder bob IS in is still there.
        self.assertIn((self.groups_root / "bobclub" / "documents").resolve(),
                      roots)

    def test_admin_sees_all_group_documents(self) -> None:
        """c. Admin and operator see every group's documents folder."""
        for who in ({"id": "alice", "admin": True},
                    {"id": "operator", "kind": "operator"}):
            roots = self.roots_for(who)
            self.assertIn(PROJECTS_ROOT, roots)
            for group in ("alice", "bob", "carol"):
                self.assertIn(
                    (self.users_root / group / "documents").resolve(), roots)
            for key in ("family", "bobclub"):
                self.assertIn(
                    (self.groups_root / key / "documents").resolve(), roots)

    def test_alias_urls_map_to_user_and_group_documents(self) -> None:
        """`/doc/u/...` and `/doc/g/<group>/...` resolve to the new folders."""
        user_file = (self.users_root / "alice" / "documents" / "plan.md")
        user_file.write_text("plan", encoding="utf-8")
        group_file = (self.groups_root / "family" / "documents" / "cal.pdf")
        group_file.write_text("pdf", encoding="utf-8")
        self.assertEqual(
            _resolve_alias_doc("u/plan.md", "alice", self.users_root),
            user_file.resolve())
        self.assertEqual(
            _resolve_alias_doc("g/family/cal.pdf", "alice", self.users_root),
            group_file.resolve())
        # Traversal and bad keys never resolve.
        for tail in ("u/../bob/documents/secret.txt",
                     "g/family/../../bob/documents/secret.txt",
                     "g/Bad Group/cal.pdf", "u/", "g/family/"):
            self.assertIsNone(
                _resolve_alias_doc(tail, "alice", self.users_root), tail)

    def test_traversal_outside_roots_still_blocked(self) -> None:
        """d. Path resolution outside the repo root stays refused.

        `_resolve_doc_path` refuses absolute/empty tails and anything that
        resolves outside the repo root; a tail that stays inside the repo
        (e.g. `users/alice/documents/../../bob/secret.txt`) is then stopped
        by the scope check — asserted in test_non_member_is_out_of_scope.
        """
        for tail in ("../etc/passwd", "users/../..", "/absolute/path", "",
                     "users/alice/../../.."):
            self.assertIsNone(_resolve_doc_path(tail), tail)
        # The in-repo traversal tail resolves, but is out of scope for a
        # non-member: no root of bob's covers alice's folder.
        resolved = _resolve_doc_path("users/alice/documents/../../bob/secret.txt")
        self.assertIsNotNone(resolved)
        roots = self.roots_for({"id": "bob", "kind": "user"})
        self.assertFalse(any(resolved.is_relative_to(root) for root in roots))

    def test_user_with_no_groups_gets_only_own_documents(self) -> None:
        """e. Regression: no group membership means no group roots."""
        dave = {"id": "dave", "kind": "user"}
        (self.users_root / "dave" / "documents").mkdir(parents=True)
        roots = self.roots_for(dave)
        self.assertEqual(roots, {(self.users_root / "dave"
                                  / "documents").resolve()})
        # Even with no groups configured at all, the own folder survives.
        roots = self.roots_for(self.alice(), groups=())
        self.assertEqual(roots, {(self.users_root / "alice"
                                  / "documents").resolve()})

    def test_group_docs_are_editable_scope(self) -> None:
        """Editable semantics unchanged: any scope root means writable."""
        scope = _doc_scope(self.alice(), self.users_root, self.groups)
        self.assertTrue(bool(scope))
        # A non-member still has only their own folder, also truthy.
        scope = _doc_scope({"id": "bob", "kind": "user"}, self.users_root,
                           self.groups)
        self.assertEqual(len(scope), 2)  # own documents + bobclub

    def test_migration_moves_old_group_tree(self) -> None:
        """Old `users/_groups/<key>/` moves whole into `groups/<key>/`."""
        old = self.users_root / "_groups" / "family"
        (old / "knowledge").mkdir(parents=True)
        (old / "documents").mkdir(parents=True)
        (old / "knowledge" / "entries.jsonl").write_text("x\n", encoding="utf-8")
        (old / "knowledge" / "vectors.jsonl").write_text("v\n", encoding="utf-8")
        (old / "documents" / "cal.pdf").write_text("pdf", encoding="utf-8")
        migrate_legacy(self.tmp, self.tmp / ".miniagent", self.users_root)
        self.assertFalse((self.users_root / "_groups").exists())
        self.assertEqual(
            (self.groups_root / "family" / "knowledge" / "entries.jsonl")
            .read_text(encoding="utf-8"), "x\n")
        self.assertTrue(
            (self.groups_root / "family" / "knowledge" / "vectors.jsonl")
            .is_file())
        self.assertTrue(
            (self.groups_root / "family" / "documents" / "cal.pdf").is_file())


if __name__ == "__main__":
    unittest.main()
