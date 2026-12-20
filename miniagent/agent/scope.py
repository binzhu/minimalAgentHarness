"""Per-user tool scope for server chats.

Admin users and the operator keep the whole workspace. A normal signed-in user
gets a few folders under `users/<id>/`: documents, pages, uploads and scratch,
plus the `documents/` folder of every shared group they belong to under
`groups/<group>/`. The same roots feed the file-tool path jail and the `bwrap`
sandbox for `run_python` and `run_terminal_command`.

Paths stay relative to the workspace root, so a file the agent writes at
`users/<id>/documents/plan.md` or `groups/<group>/documents/plan.md` is the
file the `/doc` viewer serves at `/doc/u/plan.md` or `/doc/g/<group>/plan.md`.
"""

from __future__ import annotations

import re
from pathlib import Path

from ..config import GroupSettings
from ..knowledge.scopes import groups_for

CONFINED_FOLDERS = ("documents", "pages", "uploads", "scratch")
# Files a user may edit beside their folders: their behavior preference prompt.
CONFINED_FILES = ("user_prompt.md",)
# Agent-level notes every signed-in user may write to, so Franky can record
# capability gaps and per-user preferences from any chat.
SHARED_NOTE_ROOTS = ("agents/franky/notes",)
_USER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def scoped_roots(workspace: str | Path, user_id: str,
                 groups: tuple[GroupSettings, ...] | list[GroupSettings]
                 | None = None) -> tuple[Path, ...]:
    """The writable and readable folders for one normal user.

    Includes the user's own folders and the documents folder of every group
    whose `users` list includes them.
    """
    if not _USER_ID.match(str(user_id or "")):
        raise ValueError(f"invalid user id for tool scope: {user_id!r}")
    root = Path(workspace).resolve()
    base = root / "users" / user_id
    roots: list[Path] = []
    for name in CONFINED_FOLDERS:
        folder = base / name
        folder.mkdir(parents=True, exist_ok=True)
        resolved = folder.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(
                f"user folder escapes the workspace: {folder}")
        roots.append(resolved)
    for group in groups_for(user_id, groups):
        folder = root / "groups" / group.key / "documents"
        folder.mkdir(parents=True, exist_ok=True)
        resolved = folder.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(
                f"group folder escapes the workspace: {folder}")
        roots.append(resolved)
    for name in SHARED_NOTE_ROOTS:
        folder = root / name
        folder.mkdir(parents=True, exist_ok=True)
        resolved = folder.resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(
                f"shared notes folder escapes the workspace: {folder}")
        roots.append(resolved)
    return tuple(roots)


def user_prompt_file(workspace: str | Path, user_id: str) -> Path:
    """That user's behavior preference file, `users/<user>/user_prompt.md`."""
    if not _USER_ID.match(str(user_id or "")):
        raise ValueError(f"invalid user id for user prompt: {user_id!r}")
    root = Path(workspace).resolve()
    path = (root / "users" / user_id / CONFINED_FILES[0]).resolve()
    if not path.is_relative_to(root):
        raise ValueError(f"user prompt escapes the workspace: {path}")
    return path


def user_secrets_root(workspace: str | Path, user_id: str) -> Path:
    """That user's secrets folder, created with owner-only access."""
    if not _USER_ID.match(str(user_id or "")):
        raise ValueError(f"invalid user id for secrets folder: {user_id!r}")
    root = Path(workspace).resolve()
    folder = root / "users" / user_id / "secrets"
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        folder.chmod(0o700)
    except OSError:
        pass
    return folder.resolve()


def apply_user_scope(box, workspace: str | Path, user_id: str,
                     admin: bool, groups: tuple[GroupSettings, ...]
                     | list[GroupSettings] | None = None) -> object:
    """Restrict a toolbox to one user's folders unless the user is admin.

    A normal user also gets the `documents/` folder of every group they belong
    to. Every user's secrets folder is blocked for file and shell tools, admin
    included.
    """
    box.user_id = user_id
    prompt = user_prompt_file(workspace, user_id)
    prompt.parent.mkdir(parents=True, exist_ok=True)
    if not prompt.exists():
        prompt.touch()
    box.allowed_files = (prompt,)
    if admin:
        box.allowed_roots = None
    else:
        box.allowed_roots = scoped_roots(workspace, user_id, groups)
    box.secret_roots = (user_secrets_root(workspace, user_id),)
    return box
