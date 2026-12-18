"""Bind the unified `smb` tool to a Toolbox.

The model picks a credential by name and an action. `tools.py` loads the file
from the user's secrets folder, builds a short-lived SMB connection, runs one
operation and closes it. The model never receives the password, server login
or file path.

Actions: `credentials`, `shares`, `list`, `read`, `write`, `update`,
`mkdir`, `move`, `delete` and `tags`.
A credential can name several shares; the model picks one with `share`.
"""

from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Callable

from ..agent.tools import Tool, Toolbox, ToolError
from ..config import (
    DEFAULT_TOOLS_PATH,
    ConfigError,
    SmbSettings,
    load_tool_schemas,
)
from .client import SmbClient, SmbClientError, human_size
from .id3 import describe_tags, parse_id3
from .credentials import (
    CredentialError,
    SmbCredential,
    list_credentials,
    load_credential,
)

TOOL_NAMES = ("smb",)
ACTIONS = ("credentials", "shares", "list", "read", "write", "update",
           "mkdir", "move", "delete", "tags")
TAG_PREFIX_BYTES = 512 * 1024
TAG_SUFFIX_BYTES = 128


def bind_smb_tools(
    toolbox: Toolbox,
    *,
    settings: SmbSettings,
    root: Path,
    allowed: frozenset[str] | None = None,
    schemas_path: str | Path | None = None,
    client_factory: Callable[[SmbCredential], Any] | None = None,
) -> None:
    """Register (or replace) one user's `smb` tool when `tools.smb.enabled`.

    `root` is that user's secrets folder (`users/<user>/secrets`). `allowed`
    is the agent profile's tool list; None means every tool.
    `client_factory` exists for tests; the normal path builds an `SmbClient`.
    """
    if not settings.enabled:
        return
    storage = Path(root).resolve()
    # The workspace file and shell tools must never reach the credential files.
    toolbox.secret_roots = tuple(dict.fromkeys((*toolbox.secret_roots, storage)))

    path = Path(schemas_path) if schemas_path is not None else DEFAULT_TOOLS_PATH
    specs = {spec["name"]: spec for spec in load_tool_schemas(path)}

    def make_client(credential: SmbCredential) -> Any:
        if client_factory is not None:
            return client_factory(credential)
        return SmbClient(credential, timeout=settings.timeout_seconds)

    def load(name: str | None) -> SmbCredential:
        if not str(name or "").strip():
            raise ToolError("credential is required for this action; "
                            "call smb with action 'credentials' to list names")
        try:
            return load_credential(storage, str(name).strip())
        except CredentialError as exc:
            raise ToolError(str(exc)) from None

    def resolve_share(label: str, cred: SmbCredential,
                      share: str | None) -> SmbCredential:
        """Point the credential at the requested or default share."""
        known = cred.share_names()
        wanted = str(share or "").strip()
        if wanted:
            if known and wanted not in known:
                raise ToolError(
                    f"share {wanted!r} is not configured for credential "
                    f"{label!r}; available: {', '.join(known) or 'none'}")
            return cred.with_share(wanted)
        if cred.share:
            return cred
        if len(known) == 1:
            return cred.with_share(known[0])
        raise ToolError(
            "share is required; call smb with action 'shares' and a "
            "credential name to list the shares")

    def do_credentials() -> str:
        names = list_credentials(storage)
        if not names:
            return ("No SMB credentials are configured. The operator must add "
                    "a credential file under the secrets folder.")
        return ("Available SMB credentials: " + ", ".join(names) +
                ". Call smb with action 'shares' and a credential name to "
                "list its shares, or action 'list' to browse a share.")

    def do_shares(credential: str | None) -> str:
        cred = load(credential)
        names = cred.share_names()
        if not names:
            return (f'Credential "{credential}" ({cred.summary()}) has no '
                    "shares configured")
        lines = [f'Credential "{credential}" on {cred.server} has shares '
                 f'(default: {cred.share or names[0]}):']
        for name in names:
            marker = " (default)" if name == cred.share else ""
            lines.append(f"- {name}{marker}")
        lines.append("Pass 'share' with list, read, write or update to use "
                     "one of them.")
        return "\n".join(lines)

    def do_list(credential: str | None, share: str | None,
                path_arg: str | None) -> str:
        cred = resolve_share(str(credential), load(credential), share)
        try:
            entries = make_client(cred).list_dir(path_arg or "")
        except SmbClientError as exc:
            raise ToolError(f"SMB list failed: {exc}") from None
        where = (f"/{str(path_arg).strip('/')}"
                 if str(path_arg or "").strip("/") else "/")
        lines = [f'Credential "{credential}" ({cred.summary()}), folder {where}:']
        if not entries:
            lines.append("(empty folder)")
            return "\n".join(lines)
        for item in entries:
            if item["is_dir"]:
                lines.append(f"d {item['name']}/")
            else:
                lines.append(f"f {item['name']} ({human_size(item['size'])})")
        return "\n".join(lines)

    def do_read(credential: str | None, share: str | None,
                path_arg: str | None, max_chars: int | None,
                binary: bool = False) -> str:
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip():
            raise ToolError("path must name a file on the share")
        cap = settings.max_read_chars
        if max_chars is not None:
            try:
                wanted = int(max_chars)
            except (TypeError, ValueError):
                raise ToolError("max_chars must be an integer") from None
            cap = max(500, min(wanted, settings.max_read_chars))
        max_bytes = settings.max_file_mb * 1024 * 1024
        try:
            data = make_client(cred).read_file(str(path_arg), max_bytes)
        except SmbClientError as exc:
            raise ToolError(f"SMB read failed: {exc}") from None
        if binary:
            raw = data[:cap]
            note = ""
            if len(data) > len(raw):
                note = (f"\n... [truncated, {len(data)} bytes total; "
                        "raise max_chars or use action 'tags' for ID3]")
            return base64.b64encode(raw).decode("ascii") + note
        if b"\x00" in data[:4096]:
            raise ToolError(
                f"{path_arg!r} is not a text file; pass binary true to read "
                "it as base64, or use action 'tags' for ID3 tags")
        text = data.decode("utf-8", "replace")
        if len(text) > cap:
            text = text[:cap] + f"\n... [truncated, {len(text)} chars total]"
        return text or "(empty file)"

    def do_write(credential: str | None, share: str | None,
                 path_arg: str | None, content: str | None) -> str:
        if not settings.allow_write:
            raise ToolError(
                "SMB write is disabled (tools.smb.allow_write is false)")
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip():
            raise ToolError("path must name a file on the share")
        data = str(content if content is not None else "").encode("utf-8")
        max_bytes = settings.max_file_mb * 1024 * 1024
        if len(data) > max_bytes:
            raise ToolError(
                f"content is {human_size(len(data))}, over the "
                f"tools.smb.max_file_mb limit")
        try:
            make_client(cred).write_file(str(path_arg), data)
        except SmbClientError as exc:
            raise ToolError(f"SMB write failed: {exc}") from None
        return (f'wrote {len(data)} bytes to "{path_arg}" on credential '
                f'"{credential}" ({cred.summary()})')

    def do_update(credential: str | None, share: str | None,
                  path_arg: str | None, content: str | None,
                  mode: str | None) -> str:
        if not settings.allow_write:
            raise ToolError(
                "SMB write is disabled (tools.smb.allow_write is false)")
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip():
            raise ToolError("path must name a file on the share")
        action = str(mode or "append").strip().lower()
        if action not in ("append", "prepend", "replace"):
            raise ToolError(
                f"unknown mode {mode!r}; use append, prepend or replace")
        data = str(content if content is not None else "").encode("utf-8")
        max_bytes = settings.max_file_mb * 1024 * 1024
        if len(data) > max_bytes:
            raise ToolError(
                f"content is {human_size(len(data))}, over the "
                f"tools.smb.max_file_mb limit")
        try:
            result = make_client(cred).update_file(
                str(path_arg), data, action, max_bytes)
        except SmbClientError as exc:
            raise ToolError(f"SMB update failed: {exc}") from None
        done = {"append": "appended to", "prepend": "prepended to",
                "replace": "replaced"}[action]
        return (f'{done} "{path_arg}" with {len(data)} bytes; file is now '
                f'{human_size(len(result))} on credential "{credential}" '
                f'({cred.summary()})')

    def do_mkdir(credential: str | None, share: str | None,
                 path_arg: str | None) -> str:
        if not settings.allow_write:
            raise ToolError(
                "SMB write is disabled (tools.smb.allow_write is false)")
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip("/"):
            raise ToolError("path must name a folder on the share")
        try:
            make_client(cred).make_dir(str(path_arg))
        except SmbClientError as exc:
            raise ToolError(f"SMB mkdir failed: {exc}") from None
        return (f'created folder "{path_arg}" on credential '
                f'"{credential}" ({cred.summary()})')

    def do_move(credential: str | None, share: str | None,
                path_arg: str | None, dest: str | None) -> str:
        if not settings.allow_write:
            raise ToolError(
                "SMB write is disabled (tools.smb.allow_write is false)")
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip("/"):
            raise ToolError("path must name a source file on the share")
        if not str(dest or "").strip("/"):
            raise ToolError("dest must name a destination file on the share")
        try:
            make_client(cred).move_file(str(path_arg), str(dest))
        except SmbClientError as exc:
            raise ToolError(f"SMB move failed: {exc}") from None
        return (f'moved "{path_arg}" to "{dest}" on credential '
                f'"{credential}" ({cred.summary()})')

    def do_delete(credential: str | None, share: str | None,
                  path_arg: str | None) -> str:
        if not settings.allow_write:
            raise ToolError(
                "SMB write is disabled (tools.smb.allow_write is false)")
        if not settings.allow_delete:
            raise ToolError(
                "SMB delete is disabled (tools.smb.allow_delete is false)")
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip("/"):
            raise ToolError("path must name a file on the share")
        try:
            make_client(cred).delete_file(str(path_arg))
        except SmbClientError as exc:
            raise ToolError(f"SMB delete failed: {exc}") from None
        return (f'deleted file "{path_arg}" on credential '
                f'"{credential}" ({cred.summary()})')

    def do_tags(credential: str | None, share: str | None,
                path_arg: str | None) -> str:
        cred = resolve_share(str(credential), load(credential), share)
        if not str(path_arg or "").strip():
            raise ToolError("path must name an MP3 file on the share")
        client = make_client(cred)
        try:
            prefix = client.read_prefix(str(path_arg), TAG_PREFIX_BYTES)
            suffix = client.read_suffix(str(path_arg), TAG_SUFFIX_BYTES)
        except SmbClientError as exc:
            raise ToolError(f"SMB tags failed: {exc}") from None
        return describe_tags(str(path_arg), parse_id3(prefix, suffix))

    def smb(action: str, credential: str | None = None,
            share: str | None = None, path: str | None = None,
            content: str | None = None, mode: str = "append",
            max_chars: int | None = None, binary: bool = False,
            dest: str | None = None) -> str:
        name = str(action or "").strip().lower()
        if name not in ACTIONS:
            raise ToolError(
                f"unknown action {action!r}; use one of: {', '.join(ACTIONS)}")
        if name == "credentials":
            return do_credentials()
        if name == "shares":
            return do_shares(credential)
        if name == "list":
            return do_list(credential, share, path)
        if name == "read":
            return do_read(credential, share, path, max_chars, bool(binary))
        if name == "write":
            return do_write(credential, share, path, content)
        if name == "mkdir":
            return do_mkdir(credential, share, path)
        if name == "move":
            return do_move(credential, share, path, dest)
        if name == "delete":
            return do_delete(credential, share, path)
        if name == "tags":
            return do_tags(credential, share, path)
        return do_update(credential, share, path, content, mode)

    if allowed is not None and "smb" not in allowed:
        return
    spec = specs.get("smb")
    if spec is None:
        raise ConfigError(f"tool 'smb' is missing from {path}")
    tool = Tool(
        name="smb",
        description=spec["description"],
        parameters=spec["parameters"],
        fn=smb,
    )
    if toolbox.get("smb") is None:
        toolbox.register(tool)
    else:
        toolbox.replace(tool)


__all__ = ["ACTIONS", "TOOL_NAMES", "bind_smb_tools"]
