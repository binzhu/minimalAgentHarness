"""Per-user tool scope for server chats.

Admin users and the operator keep the whole workspace. A normal signed-in user
gets only a few folders under `users/<id>/`: documents, pages, uploads and
scratch. The same roots feed the file-tool path jail and the `bwrap` sandbox
for `run_python` and `run_terminal_command`.

Paths stay relative to the workspace root, so a file the agent writes at
`users/<id>/documents/plan.md` is the same path the `/doc` viewer serves.
"""

from __future__ import annotations

import re
from pathlib import Path

CONFINED_FOLDERS = ("documents", "pages", "uploads", "scratch")
_USER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def scoped_roots(workspace: str | Path, user_id: str) -> tuple[Path, ...]:
    """The writable and readable folders for one normal user."""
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
    return tuple(roots)


def apply_user_scope(box, workspace: str | Path, user_id: str,
                     admin: bool) -> object:
    """Restrict a toolbox to one user's folders unless the user is admin."""
    box.user_id = user_id
    if admin:
        box.allowed_roots = None
    else:
        box.allowed_roots = scoped_roots(workspace, user_id)
    return box
