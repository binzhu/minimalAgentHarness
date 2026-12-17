"""Delete the files of deleted chats whose knowledge extraction has finished.

Delete only hides a chat and keeps its files so extraction can still read the
whole conversation. Once that pass is marked done, the weekly cleanup (no
model call) removes the chat's transcript, uploads and memory archive, clears
its knowledge checkpoint, and forgets the chat index entry.

A side chat's files live under its own name, so the cleanup never touches the
shared main-chat folders: it refuses any id without a `/` tail.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from ..knowledge.checkpoint import CheckpointStore
from ..log import log
from .chats import owner_of
from .conversation import FileTranscriptStore
from .userdata import UserData


def delete_chat_files(userdata: UserData, chat_id: str) -> list[str]:
    """Remove one deleted side chat's transcript, uploads and memory archive."""
    owner = owner_of(chat_id)
    if "/" not in chat_id or chat_id == owner:
        raise ValueError(f"refusing to delete shared chat files: {chat_id!r}")
    removed: list[str] = []
    transcript = FileTranscriptStore(userdata.transcripts(owner)).path(chat_id)
    if transcript.exists():
        transcript.unlink()
        removed.append(str(transcript))
    for folder in (userdata.uploads(chat_id), userdata.memory(chat_id)):
        if folder.exists():
            shutil.rmtree(folder)
            removed.append(str(folder))
    CheckpointStore(userdata.knowledge(owner)).clear(chat_id)
    return removed


def cleanup_deleted_chats(userdata: UserData, chats_index: Any) -> dict[str, int]:
    """Delete files for every deleted, extracted chat and forget its entry.

    Files go first, then the chat index entry: if a delete fails, the entry
    stays and the next weekly run retries it.
    """
    stats = {"chats": 0, "paths": 0, "failed": 0}
    for entry in chats_index.deleted_extracted():
        chat_id = str(entry.get("id") or "")
        if not chat_id:
            continue
        try:
            removed = delete_chat_files(userdata, chat_id)
        except Exception as exc:  # noqa: BLE001 - one chat must not stop the rest
            stats["failed"] += 1
            log(f"cleanup: could not delete files for {chat_id}: "
                f"{type(exc).__name__}: {exc}")
            continue
        if not chats_index.forget(chat_id):
            stats["failed"] += 1
            log(f"cleanup: files removed but entry stayed for {chat_id}")
            continue
        stats["chats"] += 1
        stats["paths"] += len(removed)
        log(f"cleanup: removed {len(removed)} path(s) for {chat_id}")
    return stats


__all__ = ["cleanup_deleted_chats", "delete_chat_files"]
