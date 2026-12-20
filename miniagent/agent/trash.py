"""Backup before delete for workspace file tools.

`delete_file` never removes an item outright. It moves the file or folder into
the workspace trashcan, keeping the acting user and the original path:

    trashcan/<user_id>/<YYYYMMDD-HHMMSS>/<original workspace-relative path>

A second delete of the same path in the same second gets a numeric suffix, so
nothing in the trashcan is overwritten.
"""

from __future__ import annotations

import re
import shutil
import time
from pathlib import Path

_USER_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def trash_root(workspace: str | Path, user_id: str) -> Path:
    """The trashcan folder for one acting user, under the workspace root."""
    key = str(user_id or "")
    if not _USER_ID.match(key):
        raise ValueError(f"invalid user id for trashcan: {user_id!r}")
    return Path(workspace).resolve() / "trashcan" / key


def _free_path(destination: Path) -> Path:
    """The destination itself, or a numbered sibling when it already exists."""
    if not destination.exists():
        return destination
    stem, suffix = destination.stem, destination.suffix
    counter = 2
    while True:
        candidate = destination.with_name(f"{stem}-{counter}{suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


def move_to_trash(workspace: str | Path, user_id: str,
                  target: str | Path, when: float | None = None) -> Path:
    """Move `target` into the trashcan and return its new path.

    `target` must be inside the workspace. The original relative path is kept
    below a timestamp folder so the backup stays easy to find and restore.
    """
    root = Path(workspace).resolve()
    source = Path(target)
    try:
        relative = source.resolve().relative_to(root)
    except ValueError:
        raise ValueError(f"path is outside the workspace: {target}") from None
    if not relative.parts:
        raise ValueError("cannot move the workspace root to the trashcan")
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(when))
    destination = root / "trashcan" / str(user_id) / stamp / relative
    destination = _free_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(source), str(destination))
    return destination


__all__ = ["move_to_trash", "trash_root"]
