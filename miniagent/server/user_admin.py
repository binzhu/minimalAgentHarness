"""Create and delete a user: the `users.json` row and the user's folder.

Both functions take a user id. `UserData` validates the id before it becomes
a path, so the id can never point outside the users folder. `delete_user` also
removes the id from every shared group in `config/server.json`. The running
server reads these files at startup, so restart it to see a change made here.
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from ..config import PROJECT_ROOT, SERVER_CONFIG_PATH, USERS_DATA_ROOT
from .userdata import UserData
from .users import USER_ID, UserStore

DEFAULT_USERS_PATH = PROJECT_ROOT / "config" / "users.json"


def _valid_id(user_id: str) -> str:
    key = str(user_id or "").strip().lower()
    if not USER_ID.match(key) or key == "operator":
        raise ValueError(f"invalid user id: {user_id!r}")
    return key


def create_user(user_id: str, name: str | None = None, *,
                users_path: Path | str = DEFAULT_USERS_PATH,
                root: Path | str = USERS_DATA_ROOT, **fields) -> dict:
    """Add the user to `users.json` and create their standard folders.

    `name` defaults to the id. Extra keyword fields (for example `email`,
    `admin`, `provider`) are stored on the `users.json` row.
    """
    key = _valid_id(user_id)
    record = {"id": key, "name": name or key, **fields}
    user = UserStore(users_path, seed=[]).upsert(record)
    UserData(root).ensure(user["id"])
    return user


def delete_user(user_id: str, *,
                users_path: Path | str = DEFAULT_USERS_PATH,
                root: Path | str = USERS_DATA_ROOT,
                server_path: Path | str = SERVER_CONFIG_PATH) -> bool:
    """Delete the user's folder, their `users.json` row, and their group entries.

    A shared group in `config/server.json` that loses its last member is
    removed too, because the config needs at least one user per group.
    Returns `True` if a row was removed from `users.json`.
    """
    key = _valid_id(user_id)
    folder = UserData(root).user_dir(key)
    if folder.exists():
        shutil.rmtree(folder)
    _remove_from_groups(key, Path(server_path))
    return UserStore(users_path, seed=[]).delete(key)


def _remove_from_groups(user_id: str, server_path: Path) -> int:
    """Drop `user_id` from every `knowledge.groups` member list.

    Returns the number of groups changed. A missing or unreadable config is
    left alone: deleting an account must not fail over it.
    """
    try:
        raw = json.loads(server_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    knowledge = raw.get("knowledge") if isinstance(raw, dict) else None
    groups = knowledge.get("groups") if isinstance(knowledge, dict) else None
    if not isinstance(groups, list):
        return 0
    changed = 0
    kept: list = []
    for group in groups:
        members = group.get("users") if isinstance(group, dict) else None
        if not isinstance(members, list):
            kept.append(group)
            continue
        remaining = [member for member in members
                     if str(member).strip().lower() != user_id]
        if len(remaining) == len(members):
            kept.append(group)
            continue
        changed += 1
        if remaining:
            group["users"] = remaining
            kept.append(group)
    if not changed:
        return 0
    knowledge["groups"] = kept
    temp = server_path.with_name(server_path.name + ".tmp")
    temp.write_text(json.dumps(raw, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    os.replace(temp, server_path)
    return changed
