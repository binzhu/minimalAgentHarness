"""One folder per user for everything personal.

Layout under `users/<user>/`:

    documents/    the user's files, served by /doc
    pages/        built web pages, served by /pages
    memory/       compaction archives per chat, records.db, plus email records
    transcripts/  one JSON file per chat
    uploads/      uploaded files per chat
    chats.json    that user's chat list
    user_prompt.md  behavior preferences appended to the main chat prompt
    onboarding.json  first sign-in record and Gmail reminder date
    gmail/        token.json and state.json for the connected mailbox
    cron/         task.json and queue.json for this user's schedule
    push/         subscriptions.json and vapid.json for this user's push
    secrets/      credential files for tools (SMB shares and others)

User ids are validated before they become paths, because the id is the folder
name. The reserved operator chat uses the same layout as any web user.
"""

from __future__ import annotations

from pathlib import Path

from ..config import GROUP_ID, USERS_DATA_ROOT
from .chats import owner_of
from .users import USER_ID


def _chat_parts(chat_id: str) -> tuple[str, str]:
    owner = owner_of(chat_id)
    tail = chat_id.split("/", 1)[1] if "/" in chat_id else ""
    return owner, tail


class UserData:
    """Paths for one user's data, rooted at `users/` by default."""

    def __init__(self, root: Path | str = USERS_DATA_ROOT) -> None:
        self.root = Path(root)

    def _path(self, user_id: str) -> Path:
        key = str(user_id or "")
        if not USER_ID.match(key):
            raise ValueError(f"invalid user id: {user_id!r}")
        return self.root / key

    def user_dir(self, user_id: str) -> Path:
        return self._path(user_id)

    def ensure(self, user_id: str) -> Path:
        """Create the user's folder and standard subfolders, if needed."""
        folder = self._path(user_id)
        for name in ("documents", "pages", "scratch", "memory", "transcripts",
                     "uploads", "gmail", "cron", "push", "secrets"):
            (folder / name).mkdir(parents=True, exist_ok=True)
        prompt = folder / "user_prompt.md"
        if not prompt.exists():
            prompt.touch()
        try:
            (folder / "secrets").chmod(0o700)
        except OSError:
            pass
        return folder

    def documents(self, user_id: str) -> Path:
        return self._path(user_id) / "documents"

    def pages(self, user_id: str) -> Path:
        return self._path(user_id) / "pages"

    def scratch(self, user_id: str) -> Path:
        return self._path(user_id) / "scratch"

    def memory(self, chat_id: str) -> Path:
        owner, tail = _chat_parts(chat_id)
        base = self._path(owner) / "memory"
        return base / tail if tail else base

    def knowledge(self, user_id: str) -> Path:
        """One user-global knowledge store, shared by all their chats."""
        return self._path(user_id) / "memory" / "knowledge"

    @property
    def groups_root(self) -> Path:
        """Root of the shared group folders, beside `users/`."""
        return self.root.parent / "groups"

    def _group_key(self, group_id: str) -> str:
        key = str(group_id or "").strip()
        if not GROUP_ID.match(key):
            raise ValueError(f"invalid group id: {group_id!r}")
        return key

    def group_dir(self, group_id: str) -> Path:
        """One shared group's folder, `groups/<group>/`."""
        return self.groups_root / self._group_key(group_id)

    def group_documents(self, group_id: str) -> Path:
        return self.group_dir(group_id) / "documents"

    def group_knowledge(self, group_id: str) -> Path:
        """One shared group's knowledge store, under `groups/<group>/`."""
        return self.group_dir(group_id) / "knowledge"

    def records(self, user_id: str) -> Path:
        """One user-global SQLite file of dated records."""
        return self._path(user_id) / "memory" / "records.db"

    def transcripts(self, user_id: str) -> Path:
        return self._path(user_id) / "transcripts"

    def uploads(self, chat_id: str) -> Path:
        owner, tail = _chat_parts(chat_id)
        base = self._path(owner) / "uploads"
        return base / tail if tail else base

    def gmail(self, user_id: str) -> Path:
        return self._path(user_id) / "gmail"

    def cron(self, user_id: str) -> Path:
        return self._path(user_id) / "cron"

    def push(self, user_id: str) -> Path:
        return self._path(user_id) / "push"

    def secrets(self, user_id: str) -> Path:
        """This user's credential folder for server-side tools."""
        folder = self._path(user_id) / "secrets"
        folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            folder.chmod(0o700)
        except OSError:
            pass
        return folder

    def chats(self, user_id: str) -> Path:
        return self._path(user_id) / "chats.json"

    def user_prompt(self, user_id: str) -> Path:
        """That user's behavior preference prompt."""
        return self._path(user_id) / "user_prompt.md"

    def has_legacy_transcript(self, user_id: str) -> bool:
        """Does a pre-chat-list transcript exist for this user?"""
        try:
            return (self.transcripts(user_id) / f"{user_id}.json").is_file()
        except ValueError:
            return False
