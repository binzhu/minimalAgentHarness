"""One-time move of old shared data trees into `users/<user>/`.

Old layout -> new layout:

    documents/<user>/       -> users/<user>/documents/
    documents/<loose file>  -> users/operator/documents/
    memory/<user>/          -> users/<user>/memory/
    .miniagent/transcripts/ -> users/<owner>/transcripts/
    .miniagent/uploads/     -> users/<owner>/uploads/
    .miniagent/chats.json   -> users/<owner>/chats.json
    .miniagent/gmail/       -> moved by GmailAccounts on startup
    cron/<user>/            -> users/<user>/cron/
    .miniagent/push.json    -> users/<user>/push/subscriptions.json
    .miniagent/vapid.json   -> users/<user>/push/vapid.json
    users/_groups/<key>/    -> groups/<key>/  (whole tree: documents, knowledge,
                              vectors and every other file)

The moves are idempotent: an entry already present at the destination is
left alone, so a restart or a second run does not duplicate or overwrite data.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from ..config import PROJECT_ROOT, USERS_DATA_ROOT
from .userdata import UserData

def _map_owner(name: str, userdata: UserData) -> str | None:
    try:
        userdata.user_dir(name)
    except ValueError:
        return None
    return name


def _move_tree(src: Path, dst: Path) -> None:
    """Move a folder's contents into dst; keep anything already there."""
    if not src.exists():
        return
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return
    for child in list(src.iterdir()):
        target = dst / child.name
        if child.is_dir():
            _move_tree(child, target)
        elif not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(child), str(target))
    try:
        src.rmdir()
    except OSError:
        pass


def _move_memory(project_root: Path, userdata: UserData) -> None:
    root = project_root / "memory"
    if not root.is_dir():
        return
    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        owner = _map_owner(child.name, userdata)
        if owner is None:
            continue
        _move_tree(child, userdata.memory(owner))
    try:
        root.rmdir()
    except OSError:
        pass


def _move_documents(project_root: Path, userdata: UserData) -> None:
    root = project_root / "documents"
    if not root.is_dir():
        return
    for child in list(root.iterdir()):
        if child.is_dir():
            owner = _map_owner(child.name, userdata)
            if owner is not None:
                _move_tree(child, userdata.documents(owner))
        else:
            _move_tree_file(child, userdata.documents("operator"))
    try:
        root.rmdir()
    except OSError:
        pass


def _move_tree_file(src: Path, dst_dir: Path) -> None:
    target = dst_dir / src.name
    counter = 2
    while target.exists():
        target = dst_dir / f"{src.stem}-{counter}{src.suffix}"
        counter += 1
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(src), str(target))


def _transcript_owners(project_root: Path, userdata: UserData) -> dict[str, str]:
    """Map transcript filename prefixes (ids and old Google subjects) to users."""
    owners: dict[str, str] = {"operator": "operator"}
    for name in ("binzhu", "sherry"):
        try:
            userdata.user_dir(name)
            owners[name] = name
        except ValueError:
            pass
    try:
        payload = json.loads((project_root / "config" / "users.json")
                             .read_text(encoding="utf-8"))
    except (OSError, ValueError):
        payload = {}
    for user in payload.get("users", []) if isinstance(payload, dict) else []:
        if not isinstance(user, dict):
            continue
        for key in ("id", "subject"):
            value = str(user.get(key) or "").strip().lower()
            if value:
                try:
                    userdata.user_dir(value)
                except ValueError:
                    continue
                owners.setdefault(value, str(user.get("id") or value))
                if key == "id":
                    owners[value] = value
    return owners


def _move_transcripts(project_root: Path, runtime_dir: Path,
                      userdata: UserData) -> None:
    root = runtime_dir / "transcripts"
    if not root.is_dir():
        return
    owners = _transcript_owners(project_root, userdata)
    for child in list(root.iterdir()):
        if not child.is_file() or child.name.startswith("."):
            continue
        stem = child.name.split(".", 1)[0]
        owner = owners.get(stem)
        if owner is None:
            owner = owners.get(stem.split("-", 1)[0])
        if owner is None:
            owner = _map_owner(stem.split("-", 1)[0], userdata)
        if owner is None:
            continue
        userdata.transcripts(owner).mkdir(parents=True, exist_ok=True)
        target = userdata.transcripts(owner) / child.name
        if not target.exists():
            shutil.move(str(child), str(target))
    try:
        root.rmdir()
    except OSError:
        pass


def _move_uploads(runtime_dir: Path, userdata: UserData) -> None:
    root = runtime_dir / "uploads"
    if not root.is_dir():
        return
    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        owner = _map_owner(child.name, userdata)
        if owner is None:
            continue
        _move_tree(child, userdata.uploads(owner))
    try:
        root.rmdir()
    except OSError:
        pass


def _move_chats(runtime_dir: Path, userdata: UserData) -> None:
    path = runtime_dir / "chats.json"
    if not path.is_file():
        return
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    users = payload.get("users") if isinstance(payload, dict) else None
    if not isinstance(users, dict):
        return
    merged: dict[str, list[dict[str, Any]]] = {}
    for user_id, entries in users.items():
        owner = _map_owner(str(user_id), userdata)
        if owner is None or not isinstance(entries, list):
            continue
        cleaned = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry = dict(entry)
            if entry.get("id") == user_id:
                entry["id"] = owner
            elif isinstance(entry.get("id"), str) and entry["id"].startswith(f"{user_id}/"):
                entry["id"] = owner + entry["id"][len(user_id):]
            cleaned.append(entry)
        merged.setdefault(owner, []).extend(cleaned)
    for owner, entries in merged.items():
        target = userdata.chats(owner)
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
                old = existing.get("chats", []) if isinstance(existing, dict) else []
            except (OSError, ValueError):
                old = []
            entries = [*old, *entries]
        temp = target.with_name(target.name + ".tmp")
        temp.write_text(json.dumps({"version": 1, "chats": entries},
                                   indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
        temp.replace(target)
    path.unlink(missing_ok=True)


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8")
    temp.replace(path)


def _move_cron(project_root: Path, userdata: UserData) -> None:
    """Move `cron/<user>/{task,queue}.json` into the user's folder."""
    root = project_root / "cron"
    if not root.is_dir():
        return
    for child in list(root.iterdir()):
        if not child.is_dir():
            continue
        try:
            target = userdata.cron(child.name)
        except ValueError:
            continue
        for name in ("task.json", "queue.json"):
            src = child / name
            dst = target / name
            if src.is_file() and not dst.exists():
                target.mkdir(parents=True, exist_ok=True)
                shutil.move(str(src), str(dst))
        try:
            child.rmdir()
        except OSError:
            pass


def _move_push(runtime: Path, userdata: UserData) -> None:
    """Move old global push subscriptions and the VAPID key per user."""
    source = runtime / "push.json"
    vapid = runtime / "vapid.json"
    if not source.is_file():
        return
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    users = payload.get("users") if isinstance(payload, dict) else None
    migrated: list[Path] = []
    if isinstance(users, dict):
        for user_id, entries in users.items():
            if not isinstance(entries, list):
                continue
            try:
                folder = userdata.push(str(user_id))
            except ValueError:
                continue
            old = [dict(entry) for entry in entries
                   if isinstance(entry, dict) and isinstance(entry.get("sub"), dict)]
            if not old:
                continue
            target = folder / "subscriptions.json"
            existing: list[dict] = []
            if target.is_file():
                try:
                    current = json.loads(target.read_text(encoding="utf-8"))
                    raw = current.get("subscriptions") if isinstance(current, dict) else None
                    existing = [dict(entry) for entry in raw
                                if isinstance(entry, dict)
                                and isinstance(entry.get("sub"), dict)] \
                        if isinstance(raw, list) else []
                except (OSError, ValueError):
                    existing = []
            known = {entry.get("sub", {}).get("endpoint")
                     for entry in existing}
            merged = existing + [entry for entry in old
                                 if entry.get("sub", {}).get("endpoint") not in known]
            _write_json(target, {"version": 1, "subscriptions": merged})
            migrated.append(folder)
    if vapid.is_file():
        for folder in migrated:
            target = folder / "vapid.json"
            if not target.exists():
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copy2(vapid, target)
    source.unlink(missing_ok=True)
    if vapid.is_file() and all((folder / "vapid.json").exists() for folder in migrated):
        vapid.unlink(missing_ok=True)


def _move_groups(userdata: UserData) -> None:
    """Move `users/_groups/<key>/` into the sibling `groups/<key>/` tree."""
    old_root = userdata.root / "_groups"
    if not old_root.is_dir():
        return
    target_root = userdata.groups_root
    for child in list(old_root.iterdir()):
        target = target_root / child.name
        if child.is_dir():
            _move_tree(child, target)
        elif not target.exists():
            target_root.mkdir(parents=True, exist_ok=True)
            shutil.move(str(child), str(target))
    try:
        old_root.rmdir()
    except OSError:
        pass


def migrate_legacy(project_root: Path | str = PROJECT_ROOT,
                   runtime_dir: Path | str = Path(".miniagent"),
                   users_root: Path | str = USERS_DATA_ROOT) -> None:
    """Move all old shared data trees into the per-user folders once."""
    project = Path(project_root)
    runtime = Path(runtime_dir)
    userdata = UserData(users_root)
    _move_groups(userdata)
    _move_memory(project, userdata)
    _move_documents(project, userdata)
    _move_transcripts(project, runtime, userdata)
    _move_uploads(runtime, userdata)
    _move_chats(runtime, userdata)
    _move_cron(project, userdata)
    _move_push(runtime, userdata)
