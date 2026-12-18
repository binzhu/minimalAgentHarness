"""Tests for the unified SMB tool, credential store and secrets-folder guard.

Run with:

    python3 -m unittest tests.miniagent.smb.test_smb -v
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from miniagent.agent.scope import apply_user_scope, user_secrets_root
from miniagent.agent.tools import Toolbox, build_toolbox
from miniagent.config import ConfigError, SmbSettings, ToolsSettings, load_server_config
from miniagent.server.userdata import UserData
from miniagent.smb.client import SmbClient, SmbClientError, split_share_path
from miniagent.smb.credentials import (
    SmbCredential,
    list_credentials,
    load_credential,
)
from miniagent.smb.tools import bind_smb_tools


class FakeClient:
    def __init__(self, credential: SmbCredential, files: dict[str, bytes]):
        self.credential = credential
        self.files = files
        self.written: dict[str, bytes] = {}
        self.dirs: set[str] = set()
        self.calls: list[tuple] = []

    def list_dir(self, path=None):
        self.calls.append(("list_dir", path))
        return [
            {"name": "Docs", "is_dir": True, "size": 0},
            {"name": "notes.txt", "is_dir": False,
             "size": len(self.files["notes.txt"])},
        ]

    def read_file(self, path: str, max_bytes: int) -> bytes:
        self.calls.append(("read_file", path, max_bytes))
        data = self.files[path]
        if len(data) > max_bytes:
            raise SmbClientError("file is over the tools.smb.max_file_mb limit")
        return data

    def write_file(self, path: str, data: bytes) -> None:
        self.calls.append(("write_file", path))
        self.written[path] = data
        self.files[path] = data

    def read_prefix(self, path: str, max_bytes: int) -> bytes:
        self.calls.append(("read_prefix", path, max_bytes))
        if path not in self.files:
            raise SmbClientError(f"file does not exist: {path}")
        return self.files[path][:max_bytes]

    def read_suffix(self, path: str, max_bytes: int) -> bytes:
        self.calls.append(("read_suffix", path, max_bytes))
        if path not in self.files:
            raise SmbClientError(f"file does not exist: {path}")
        return self.files[path][-max_bytes:]

    def move_file(self, source: str, destination: str) -> None:
        self.calls.append(("move_file", source, destination))
        if source not in self.files:
            raise SmbClientError(f"file does not exist: {source}")
        if destination in self.files:
            raise SmbClientError(f"destination already exists: {destination}")
        self.files[destination] = self.files.pop(source)
        parent = destination.rsplit("/", 1)[0] if "/" in destination else ""
        if parent:
            self.dirs.add(parent)

    def make_dir(self, path: str) -> None:
        self.calls.append(("make_dir", path))
        self.dirs.add(path)

    def delete_file(self, path: str) -> None:
        self.calls.append(("delete_file", path))
        if path not in self.files:
            raise SmbClientError(f"file does not exist: {path}")
        del self.files[path]

    def update_file(self, path: str, data: bytes, mode: str,
                    max_bytes: int) -> bytes:
        self.calls.append(("update_file", path, mode))
        if mode != "replace":
            if path not in self.files:
                raise SmbClientError(f"file does not exist: {path}")
            existing = self.files[path]
            combined = (existing + data if mode == "append"
                        else data + existing)
        else:
            combined = data
        if len(combined) > max_bytes:
            raise SmbClientError(
                "updated file is over the tools.smb.max_file_mb limit")
        self.files[path] = combined
        self.written[path] = combined
        return combined


class CredentialTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(tempfile.mkdtemp())
        self.root = self.workspace / "users" / "alice" / "secrets"
        self.folder = self.root / "smb"
        self.folder.mkdir(parents=True)

    def write(self, name: str, data: dict) -> Path:
        path = self.folder / f"{name}.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_load_and_list_credential(self) -> None:
        self.write("nas", {
            "server": "192.168.1.10", "share": "docs",
            "username": "alice", "password": "pw", "domain": "WORK",
        })
        self.write("other", {
            "server": "10.0.0.2", "share": "srv",
            "username": "bob", "password_env": "SMB_OTHER_PW",
        })
        self.assertEqual(list_credentials(self.root), ["nas", "other"])
        cred = load_credential(self.root, "nas")
        self.assertEqual(cred.login, "WORK\\alice")
        self.assertEqual(cred.port, 445)
        with mock.patch.dict(os.environ, {"SMB_OTHER_PW": "secret2"}):
            other = load_credential(self.root, "other")
        self.assertEqual(other.password, "secret2")
        self.assertEqual(other.login, "bob")

    def test_multiple_shares_field(self) -> None:
        self.write("multi", {
            "server": "nas", "shares": ["docs", "photos", "docs"],
            "username": "alice", "password": "pw",
        })
        cred = load_credential(self.root, "multi")
        self.assertEqual(cred.share, "")
        self.assertEqual(cred.share_names(), ("docs", "photos"))
        self.assertEqual(cred.summary(), "nas")
        picked = cred.with_share("photos")
        self.assertEqual(picked.summary(), "nas/photos")
        self.assertEqual(picked.share_names(), ("docs", "photos"))
        self.write("default", {
            "server": "nas", "share": "docs", "shares": ["docs", "photos"],
            "username": "alice", "password": "pw",
        })
        self.assertEqual(load_credential(self.root, "default").share_names(),
                         ("docs", "photos"))
        self.write("none", {"server": "nas", "username": "u",
                           "password": "pw"})
        with self.assertRaisesRegex(Exception, "needs 'share' or 'shares'"):
            load_credential(self.root, "none")
        self.write("bad", {"server": "nas", "shares": "docs",
                          "username": "u", "password": "pw"})
        with self.assertRaisesRegex(Exception, "list of share names"):
            load_credential(self.root, "bad")
        self.write("path", {"server": "nas", "shares": ["a/b"],
                           "username": "u", "password": "pw"})
        with self.assertRaisesRegex(Exception, "one share name"):
            load_credential(self.root, "path")
        self.write("mismatch", {"server": "nas", "share": "other",
                                "shares": ["docs"],
                                "username": "u", "password": "pw"})
        with self.assertRaisesRegex(Exception, "not in 'shares'"):
            load_credential(self.root, "mismatch")

    def test_missing_env_and_bad_files_are_clear(self) -> None:
        self.write("broken", {"server": "h", "share": "s",
                              "username": "u", "password_env": "NO_SUCH_VAR"})
        with self.assertRaisesRegex(Exception, "NO_SUCH_VAR"):
            load_credential(self.root, "broken")
        with self.assertRaisesRegex(Exception, "no SMB credential"):
            load_credential(self.root, "missing")
        with self.assertRaisesRegex(Exception, "invalid credential name"):
            load_credential(self.root, "../outside")
        self.folder.joinpath("bad.json").write_text('{"server": 1}',
                                                    encoding="utf-8")
        with self.assertRaisesRegex(Exception, "needs a non-empty 'server'"):
            load_credential(self.root, "bad")

    def test_secrets_folder_is_per_user_and_private(self) -> None:
        data = UserData(self.workspace / "users")
        alice = data.secrets("alice")
        bob = data.secrets("bob")
        self.assertEqual(alice, self.workspace / "users" / "alice" / "secrets")
        self.assertNotEqual(alice, bob)
        self.assertEqual(stat.S_IMODE(alice.stat().st_mode), 0o700)
        self.assertEqual(user_secrets_root(self.workspace, "alice"),
                         alice.resolve())


class ClientTest(unittest.TestCase):
    def test_split_path_rejects_traversal(self) -> None:
        self.assertEqual(split_share_path("Docs\\2026/a.txt"),
                         ("Docs", "2026", "a.txt"))
        with self.assertRaises(SmbClientError):
            split_share_path("../secret.txt")

    def test_unc_and_session_cleanup(self) -> None:
        cred = SmbCredential("192.168.1.10", "docs", "alice", "pw")
        smb = SmbClient(cred, timeout=5)
        self.assertEqual(smb.unc("Docs/a.txt"), "\\\\192.168.1.10\\docs\\Docs\\a.txt")
        closed = []
        smb._module = mock.Mock()
        smb._module.delete_session.side_effect = lambda s: closed.append(s)
        with smb._session() as mod:
            self.assertIs(mod, smb._module)
        smb._module.register_session.assert_called_once_with(
            "192.168.1.10", username="alice", password="pw", port=445,
            connection_timeout=5.0)
        self.assertEqual(closed, ["192.168.1.10"])


class ToolsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace = Path(tempfile.mkdtemp())
        self.root = self.workspace / "users" / "operator" / "secrets"
        folder = self.root / "smb"
        folder.mkdir(parents=True)
        (folder / "nas.json").write_text(json.dumps({
            "server": "192.168.1.10", "share": "docs",
            "username": "alice", "password": "pw",
        }), encoding="utf-8")
        self.text = "hello world " * 100
        self.files = {"notes.txt": self.text.encode(),
                      "blob.bin": b"\x00\x01\x02"}
        self.created: list[FakeClient] = []

        def factory(cred: SmbCredential) -> FakeClient:
            client = FakeClient(cred, self.files)
            self.created.append(client)
            return client

        self.box = Toolbox(self.workspace)
        bind_smb_tools(
            self.box, settings=SmbSettings(enabled=True), root=self.root,
            client_factory=factory,
        )

    def call(self, name: str, **args) -> str:
        return self.call_on(self.box, name, **args)

    def call_on(self, box: Toolbox, name: str, **args) -> str:
        return box.call(name, json.dumps(args))

    def test_credentials_list_only_names(self) -> None:
        out = self.call("smb", action="credentials")
        self.assertIn("nas", out)
        self.assertNotIn("pw", out)
        self.assertNotIn("192.168.1.10", out)

    def test_list_read_and_write(self) -> None:
        out = self.call("smb", action="list", credential="nas")
        self.assertIn("d Docs/", out)
        self.assertIn("f notes.txt (1.2 KB)", out)
        out = self.call("smb", action="read", credential="nas",
                        path="notes.txt")
        self.assertEqual(out, self.text)
        out = self.call("smb", action="read", credential="nas",
                        path="notes.txt", max_chars=500)
        self.assertIn("truncated", out)
        out = self.call("smb", action="read", credential="nas",
                        path="blob.bin")
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("not a text file", out)
        out = self.call("smb", action="write", credential="nas",
                        path="out.txt", content="data")
        self.assertIn("wrote 4 bytes", out)
        self.assertEqual(self.created[-1].written["out.txt"], b"data")

    def test_shares_action_and_share_selection(self) -> None:
        folder = self.root / "smb"
        (folder / "multi.json").write_text(json.dumps({
            "server": "192.168.1.10", "shares": ["docs", "photos"],
            "username": "alice", "password": "pw",
        }), encoding="utf-8")
        out = self.call("smb", action="shares", credential="multi")
        self.assertIn("docs", out)
        self.assertIn("photos", out)
        self.assertNotIn("pw", out)
        out = self.call("smb", action="list", credential="multi")
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("share is required", out)
        out = self.call("smb", action="list", credential="multi", share="docs")
        self.assertIn("d Docs/", out)
        self.assertEqual(self.created[-1].credential.share, "docs")
        out = self.call("smb", action="list", credential="multi", share="nope")
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("not configured", out)
        out = self.call("smb", action="shares", credential="nas")
        self.assertIn("docs", out)
        out = self.call("smb", action="list", credential="nas", share="photos")
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("not configured", out)

    def test_mkdir_and_delete(self) -> None:
        out = self.call("smb", action="mkdir", credential="nas",
                        path="Docs/2026")
        self.assertIn("created folder", out)
        self.assertIn("Docs/2026", self.created[-1].dirs)
        out = self.call("smb", action="delete", credential="nas",
                        path="notes.txt")
        self.assertIn("deleted file", out)
        self.assertNotIn("notes.txt", self.files)
        out = self.call("smb", action="delete", credential="nas",
                        path="missing.txt")
        self.assertTrue(out.startswith("ERROR:"), out)
        out = self.call("smb", action="mkdir", credential="nas", path="/")
        self.assertTrue(out.startswith("ERROR:"), out)
        out = self.call("smb", action="delete", credential="nas", path="")
        self.assertTrue(out.startswith("ERROR:"), out)
        box = Toolbox(self.workspace)
        bind_smb_tools(
            box, settings=SmbSettings(enabled=True, allow_write=False),
            root=self.root,
            client_factory=lambda cred: FakeClient(cred, self.files),
        )
        for action in ("mkdir", "delete"):
            out = box.call("smb", json.dumps({
                "action": action, "credential": "nas", "path": "x"}))
            self.assertIn("SMB write is disabled", out)
        box = Toolbox(self.workspace)
        bind_smb_tools(
            box, settings=SmbSettings(enabled=True, allow_delete=False),
            root=self.root,
            client_factory=lambda cred: FakeClient(cred, self.files),
        )
        out = box.call("smb", json.dumps({
            "action": "delete", "credential": "nas", "path": "notes.txt"}))
        self.assertIn("SMB delete is disabled", out)

    def test_update_append_prepend_replace(self) -> None:
        out = self.call("smb", action="update", credential="nas",
                        path="notes.txt", content="END")
        self.assertIn("appended", out)
        self.assertTrue(self.files["notes.txt"].endswith(b"END"))
        out = self.call("smb", action="update", credential="nas",
                        path="notes.txt", content="START", mode="prepend")
        self.assertIn("prepended", out)
        self.assertTrue(self.files["notes.txt"].startswith(b"START"))
        out = self.call("smb", action="update", credential="nas",
                        path="notes.txt", content="new", mode="replace")
        self.assertIn("replaced", out)
        self.assertEqual(self.files["notes.txt"], b"new")
        out = self.call("smb", action="update", credential="nas",
                        path="missing.txt", content="x")
        self.assertIn("file does not exist", out)
        out = self.call("smb", action="update", credential="nas",
                        path="notes.txt", content="x", mode="bogus")
        self.assertTrue(out.startswith("ERROR:"), out)

    def test_move_rename_and_create_folders(self) -> None:
        out = self.call("smb", action="move", credential="nas",
                        path="notes.txt", dest="Music/阿桑/[单曲]/song.mp3")
        self.assertIn("moved", out)
        self.assertNotIn("notes.txt", self.files)
        self.assertIn("Music/阿桑/[单曲]/song.mp3", self.files)
        self.assertIn("Music/阿桑/[单曲]", self.created[-1].dirs)
        self.files["dup.mp3"] = b"x"
        out = self.call("smb", action="move", credential="nas",
                        path="dup.mp3", dest="Music/阿桑/[单曲]/song.mp3")
        self.assertTrue(out.startswith("ERROR:"), out)
        self.assertIn("destination already exists", out)
        out = self.call("smb", action="move", credential="nas",
                        path="missing.mp3", dest="x.mp3")
        self.assertIn("does not exist", out)
        out = self.call("smb", action="move", credential="nas", path="")
        self.assertTrue(out.startswith("ERROR:"), out)
        box = Toolbox(self.workspace)
        bind_smb_tools(
            box, settings=SmbSettings(enabled=True, allow_write=False),
            root=self.root,
            client_factory=lambda cred: FakeClient(cred, self.files),
        )
        out = box.call("smb", json.dumps({
            "action": "move", "credential": "nas", "path": "x",
            "dest": "y"}))
        self.assertIn("SMB write is disabled", out)

    def test_read_binary_and_id3_tags(self) -> None:
        import base64
        self.files["cover.bin"] = b"\x89PNG\x00\x01"
        out = self.call("smb", action="read", credential="nas",
                        path="cover.bin", binary=True)
        self.assertEqual(base64.b64decode(out), b"\x89PNG\x00\x01")
        out = self.call("smb", action="read", credential="nas",
                        path="cover.bin")
        self.assertIn("binary true", out)

        def frame(fid: str, text: str) -> bytes:
            payload = b"\x03" + text.encode("utf-8")
            return (fid.encode() + len(payload).to_bytes(4, "big")
                    + b"\x00\x00" + payload)

        body = frame("TIT2", "叶子")
        body += frame("TPE1", "阿桑") + frame("TALB", "寂寞在唱歌")
        body += frame("TYER", "2005") + frame("TRCK", "1/10")
        size = len(body)
        syncsafe = bytes([(size >> 21) & 0x7f, (size >> 14) & 0x7f,
                          (size >> 7) & 0x7f, size & 0x7f])
        self.files["Song.MP3"] = b"ID3\x03\x00\x00" + syncsafe + body + b"\xff" * 100
        out = self.call("smb", action="tags", credential="nas",
                        path="Song.MP3")
        self.assertIn("title: 叶子", out)
        self.assertIn("artist: 阿桑", out)
        self.assertIn("album: 寂寞在唱歌", out)
        self.assertIn("year: 2005", out)
        self.assertIn("track: 1/10", out)
        self.assertNotIn("pw", out)
        self.files["plain.bin"] = b""
        out = self.call("smb", action="tags", credential="nas",
                        path="plain.bin")
        self.assertIn("No ID3 tags", out)
        out = self.call("smb", action="tags", credential="nas",
                        path="missing.mp3")
        self.assertIn("does not exist", out)

    def test_bad_action_missing_credential_and_disabled_write(self) -> None:
        out = self.call("smb", action="bogus")
        self.assertIn("unknown action", out)
        out = self.call("smb", action="list")
        self.assertIn("credential is required", out)
        out = self.call("smb", action="list", credential="nope")
        self.assertIn("no SMB credential named 'nope'", out)
        box = Toolbox(self.workspace)
        bind_smb_tools(
            box, settings=SmbSettings(enabled=True, allow_write=False),
            root=self.root,
            client_factory=lambda cred: FakeClient(cred, self.files),
        )
        out = box.call("smb", json.dumps({
            "action": "write", "credential": "nas", "path": "x",
            "content": "y"}))
        self.assertIn("SMB write is disabled", out)
        out = box.call("smb", json.dumps({
            "action": "update", "credential": "nas", "path": "x",
            "content": "y"}))
        self.assertIn("SMB write is disabled", out)

    def test_secrets_folder_blocked_from_file_and_shell_tools(self) -> None:
        box = build_toolbox(
            self.workspace,
            tool_settings=ToolsSettings(),
            agent_tools=frozenset({"read_file", "write_file", "list_dir",
                                   "run_terminal_command", "run_python"}),
        )
        apply_user_scope(box, self.workspace, "operator", True)
        target = "users/operator/secrets/smb/nas.json"
        for name, args in (
            ("read_file", {"path": target}),
            ("write_file", {"path": target, "content": "x"}),
            ("list_dir", {"path": "users/operator/secrets"}),
        ):
            out = self.call_on(box, name, **args)
            self.assertTrue(out.startswith("ERROR:"), (name, out))
            self.assertIn("secrets folder", out)
        out = self.call_on(box, "list_dir", path="users/operator")
        self.assertNotIn("secrets", out)
        out = self.call_on(box, "run_terminal_command",
                           command="cat users/operator/secrets/smb/nas.json")
        self.assertIn("cannot access the secrets folder", out)
        out = self.call_on(
            box, "run_python",
            code="print(open('users/operator/secrets/smb/nas.json').read())")
        self.assertIn("cannot access the secrets folder", out)

    def test_each_user_reads_only_own_smb_credentials(self) -> None:
        box = Toolbox(self.workspace)
        bind_smb_tools(
            box, settings=SmbSettings(enabled=True), root=self.root,
            allowed=frozenset({"smb"}),
            client_factory=lambda cred: FakeClient(cred, self.files),
        )
        self.assertIn("smb", box.names)
        self.assertIn(self.root.resolve(), box.secret_roots)
        # Another user's secrets folder is not bound to this user's toolbox.
        other = self.workspace / "users" / "bob" / "secrets"
        other.mkdir(parents=True)
        (other / "smb").mkdir()
        (other / "smb" / "bobnas.json").write_text(json.dumps({
            "server": "10.0.0.2", "share": "b", "username": "b",
            "password": "pw"}), encoding="utf-8")
        out = box.call("smb", json.dumps({"action": "credentials"}))
        self.assertIn("nas", out)
        self.assertNotIn("bobnas", out)

    def test_build_toolbox_does_not_bind_smb_without_a_user(self) -> None:
        box = build_toolbox(
            self.workspace,
            tool_settings=ToolsSettings(smb=SmbSettings(enabled=True)),
            agent_tools=frozenset({"smb"}),
        )
        self.assertNotIn("smb", box.names)
        self.assertEqual(box.secret_roots, ())


class ConfigTest(unittest.TestCase):
    def write_config(self, data: dict) -> Path:
        path = Path(tempfile.mkdtemp()) / "server.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_smb_block_parsing_and_defaults(self) -> None:
        default = load_server_config(self.write_config({}))
        self.assertFalse(default.tools.smb.enabled)
        config = load_server_config(self.write_config({
            "tools": {"smb": {
                "enabled": True, "max_read_chars": 2000,
                "max_file_mb": 5, "timeout_seconds": 45,
                "allow_write": False, "allow_delete": False,
            }}
        }))
        smb = config.tools.smb
        self.assertTrue(smb.enabled)
        self.assertEqual((smb.max_read_chars, smb.max_file_mb,
                          smb.timeout_seconds, smb.allow_write,
                          smb.allow_delete),
                         (2000, 5, 45, False, False))
        with self.assertRaises(ConfigError):
            load_server_config(self.write_config(
                {"tools": {"smb": {"secrets_dir": "secrets"}}}))

    def test_bad_smb_setting_is_an_error(self) -> None:
        with self.assertRaises(ConfigError):
            load_server_config(self.write_config(
                {"tools": {"smb": {"bogus": 1}}}))
        with self.assertRaises(ConfigError):
            load_server_config(self.write_config(
                {"tools": {"smb": {"max_file_mb": 0}}}))


if __name__ == "__main__":
    unittest.main()
