"""The chats each user has, and what they are called.

One account used to own exactly one conversation, so the account id *was* the
chat id. This file breaks that: a user now has a list of chats, each with its
own id, and the id is what the transcript store, the uploads folder and the
archive are keyed by.

Each user has their own small JSON file, `users/<user>/chats.json` (a title
and two timestamps per chat). It is the index that says which transcripts
exist and what they are called; transcript bytes live in the same user folder
under `transcripts/`.

Two id shapes, on purpose:

* a chat made before this module has the id equal to the user id (`alice`), so
  its transcript, uploads and archive keep their old paths and nothing has to
  be moved,
* a new chat is `<user>/<random>` (`alice/3f9a1c2b`), which keeps every chat in
  one namespace and its owner readable from the id alone.

A deleted chat stays in the file as `deleted: true`: it leaves the page but its
transcript, uploads and archive stay on disk, so a delete is never a loss of
data, and a legacy transcript cannot be adopted a second time. Deleted chats
stay eligible for knowledge extraction; once a pass completes, the entry is
marked `extracted: true`, and the weekly cleanup can then remove its files and
forget the entry.

One chat per user is the main chat: the id equal to the user id (or the oldest
live chat when there is none). It cannot be deleted, so a user always keeps a
persistent conversation; every other chat is a deletable side chat.

A title has a `source`: `placeholder` (the random phrase), `auto` (the model
named it after the first answer) or `user` (the person typed it). Only a
placeholder is replaced by a generated title, so a name the person chose
survives every later turn.
"""

from __future__ import annotations

import json
import os
import random
import re
import secrets
import threading
import time
from pathlib import Path
from typing import Callable

# Titles a chat starts with, until the person renames it: an adjective and a
# noun, e.g. "fantastic bike". Two short lists give a few hundred names, which
# is enough to tell a handful of chats apart at a glance.
ADJECTIVES = (
    "fantastic", "quiet", "brave", "golden", "clever", "gentle", "rapid",
    "bright", "hidden", "lucky", "silent", "arctic", "copper", "velvet",
    "sunny", "wandering",
)
NOUNS = (
    "bike", "lantern", "harbour", "rocket", "meadow", "otter", "compass",
    "kettle", "glacier", "violin", "pillow", "canyon", "beacon", "puzzle",
    "sailboat", "marble",
)

# A title is one short line: it is drawn in a narrow drawer and stored in a
# JSON file read on every page load, so a pasted essay is cut, not kept.
MAX_TITLE = 120

# The persistent main chat has a fixed name of its own, not a random phrase.
MAIN_TITLE = "Franky"

# A chat id names a file, a folder and a URL query value, so it may not hold a
# path: a user id (letters, digits, `_`, `-`) and optionally one `/` and a
# short random tail.
CHAT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}(?:/[a-z0-9]{1,32})?$")


def placeholder_title(rng: random.Random | None = None) -> str:
    """A chat's first name: a random phrase, not a count or a timestamp."""
    pick = rng or random
    return f"{pick.choice(ADJECTIVES)} {pick.choice(NOUNS)}"


def owner_of(chat_id: str) -> str:
    """The user a chat id belongs to, readable from the id alone."""
    return (chat_id or "").split("/", 1)[0]


class ChatIndex:
    """Every user's chats: ids, titles, and the two timestamps.

    Thread safe: an HTTP handler may list, create, rename or delete while
    another chat's turn is running, and each of those writes the whole file.
    """

    VERSION = 1

    def __init__(self, root: Path | str,
                 legacy: Callable[[str], bool] | None = None) -> None:
        self.root = Path(root)
        # Asked once per user, the first time their list is read: does a chat
        # from before this module exist for them? `True` makes that transcript
        # the first chat instead of leaving it unlisted on disk.
        self._legacy = legacy
        self._lock = threading.RLock()
        self._users: dict[str, list[dict]] = {}
        self._load()

    # -- reading ------------------------------------------------------------ #

    def list(self, user_id: str) -> list[dict]:
        """This user's chats, newest activity first. Deleted ones are left out.

        A user with no live chat gets one here: the transcript they had before
        chats were a list, or a brand-new chat. So the page can always open
        something, and deleting the last chat leaves a fresh one behind.
        """
        with self._lock:
            entries = self._live(user_id)
            if not entries:
                adopted = user_id if self._has_legacy(user_id) else None
                entry = self.create(user_id, chat_id=adopted, main=True)
                return [{**entry, "main": True}]
            main = self._main_id(user_id, entries)
            return [{**entry, "main": entry["id"] == main}
                    for entry in entries]

    def all_live(self) -> list[dict]:
        """Every live chat across users, adopting legacy transcripts.

        Used by the weekly verify pass. It does not create a chat for a
        user who has neither a list entry nor a legacy transcript; only users
        with a real record are returned.
        """
        with self._lock:
            users = set(self._users)
            try:
                users.update(folder.name for folder in self.root.iterdir()
                             if folder.is_dir())
            except OSError:
                pass
            out: list[dict] = []
            for user_id in sorted(users):
                entries = self._live(user_id)
                if not entries and self._has_legacy(user_id):
                    entries = [self.create(user_id, chat_id=user_id, main=True)]
                if not entries:
                    continue
                main = self._main_id(user_id, entries)
                out.extend({**entry, "main": entry["id"] == main}
                           for entry in entries)
            return out

    def all_extractable(self) -> list[dict]:
        """Every chat the knowledge worker still reads: live and deleted.

        A deleted chat is included until its extraction is marked done. Live
        chats keep their `main` flag; deleted entries carry `deleted: true`.
        """
        with self._lock:
            out = self.all_live()
            for user_id in sorted(self._users):
                for entry in self._users.get(user_id, []):
                    if entry.get("deleted") and not entry.get("extracted"):
                        out.append({**entry, "deleted": True, "main": False})
            return out

    def deleted_extracted(self) -> list[dict]:
        """Deleted chats whose knowledge extraction has finished."""
        with self._lock:
            return [
                {**entry, "main": False}
                for user_id in sorted(self._users)
                for entry in self._users.get(user_id, [])
                if entry.get("deleted") and entry.get("extracted")
            ]

    def mark_extracted(self, chat_id: str) -> bool:
        """Mark a deleted chat's extraction done so cleanup can remove it."""
        owner = owner_of(chat_id)
        with self._lock:
            for entry in self._users.get(owner, []):
                if entry["id"] != chat_id or not entry.get("deleted"):
                    continue
                entry["extracted"] = True
                self._save(owner)
                return True
            return False

    def forget(self, chat_id: str) -> bool:
        """Remove a deleted, extracted chat's entry after its files are gone."""
        owner = owner_of(chat_id)
        with self._lock:
            entries = self._users.get(owner, [])
            kept = [entry for entry in entries
                    if not (entry["id"] == chat_id
                            and entry.get("deleted")
                            and entry.get("extracted"))]
            if len(kept) == len(entries):
                return False
            self._users[owner] = kept
            self._save(owner)
            return True

    def get(self, user_id: str, chat_id: str) -> dict | None:
        """One live chat, or `None` — which is also how a deleted one reads."""
        with self._lock:
            for entry in self._live(user_id):
                if entry["id"] == chat_id:
                    return dict(entry)
            return None

    def main_id(self, user_id: str) -> str | None:
        """The user's persistent chat, or `None` before they have one.

        It is the chat whose id equals the user id (the one from before chats
        were a list), or the oldest live chat when there is none. Side chats
        can be deleted; this one cannot, so a user always keeps it.
        """
        with self._lock:
            entries = self._live(user_id)
            return self._main_id(user_id, entries) if entries else None

    def is_main(self, user_id: str, chat_id: str) -> bool:
        return self.main_id(user_id) == chat_id

    # -- writing ------------------------------------------------------------ #

    def create(self, user_id: str, chat_id: str | None = None,
               title: str | None = None, main: bool = False) -> dict:
        """Add a chat and return it.

        `chat_id` is only passed for a chat that already had a transcript
        before this module existed; every new chat gets a random tail, so two
        chats can never be confused for one another. A main chat (the first
        one, or the legacy chat with the user id) is named `MAIN_TITLE` and
        keeps that name: the model does not rename it.
        """
        now = time.time()
        chosen = chat_id or f"{user_id}/{secrets.token_hex(4)}"
        is_main = main or chosen == user_id
        entry = {
            "id": chosen,
            "title": _clean_title(title) or
                     (MAIN_TITLE if is_main else placeholder_title()),
            # Where the name came from: the placeholder phrase, the model after
            # the first turn, or the person themselves. A "user" title is
            # never replaced by a generated one.
            "source": "user" if is_main else "placeholder",
            "created": now,
            "updated": now,
            "deleted": False,
            "extracted": False,
        }
        with self._lock:
            self._users.setdefault(user_id, []).append(entry)
            self._save(user_id)
            return dict(entry)

    def ensure(self, user_id: str, chat_id: str) -> dict | None:
        """Make this exact chat exist, and change nothing if it already does.

        Startup uses it for the operator's chat: the agent behind it is built
        before any page asks, so its id has to be in the list already, or the
        first request would find none and make a second, empty chat beside it.
        """
        with self._lock:
            for entry in self._users.get(user_id, []):
                if entry["id"] == chat_id:
                    if entry.get("deleted"):
                        entry["deleted"] = False
                        self._save(user_id)
                    return dict(entry)
            return self.create(user_id, chat_id=chat_id)

    def rename(self, user_id: str, chat_id: str, title: str) -> dict | None:
        """Set a chat's title. An empty title is kept as empty: the page has a
        placeholder for it, and a half-typed name must not be replaced by a
        random one."""
        with self._lock:
            for entry in self._live(user_id):
                if entry["id"] != chat_id:
                    continue
                entry["title"] = (title or "").strip()[:MAX_TITLE]
                entry["source"] = "user"
                entry["updated"] = time.time()
                self._save(user_id)
                return dict(entry)
            return None

    def auto_title(self, user_id: str, chat_id: str, title: str) -> dict | None:
        """Give a chat the model's name for it, unless the person named it.

        Called after the first answer, from a background thread. A person's own
        title wins for good: a rename that lands while the model is still
        answering must not be overwritten a second later.
        """
        text = _clean_title(title)
        if not text:
            return None
        with self._lock:
            for entry in self._live(user_id):
                if entry["id"] != chat_id:
                    continue
                if entry.get("source") == "user":
                    return dict(entry)
                entry["title"] = text[:MAX_TITLE]
                entry["source"] = "auto"
                self._save(user_id)
                return dict(entry)
            return None

    def touch(self, user_id: str, chat_id: str) -> None:
        """Mark a chat as used now, so the list can put it first."""
        with self._lock:
            for entry in self._live(user_id):
                if entry["id"] == chat_id:
                    entry["updated"] = time.time()
                    self._save(user_id)
                    return

    def remove(self, user_id: str, chat_id: str) -> bool:
        """Hide a chat from the list. Its files stay on disk on purpose.

        The main chat is refused: it is the user's persistent conversation.
        """
        with self._lock:
            entries = self._live(user_id)
            main = self._main_id(user_id, entries) if entries else None
            for entry in entries:
                if entry["id"] != chat_id:
                    continue
                if entry["id"] == main:
                    return False
                entry["deleted"] = True
                entry["extracted"] = False
                entry["updated"] = time.time()
                self._save(user_id)
                return True
            return False

    # -- internals ---------------------------------------------------------- #

    def _has_legacy(self, user_id: str) -> bool:
        if self._legacy is None:
            return False
        try:
            return bool(self._legacy(user_id))
        except Exception:  # noqa: BLE001 - a probing failure is not fatal
            return False

    def _main_id(self, user_id: str, entries: list[dict]) -> str:
        for entry in entries:
            if entry["id"] == user_id:
                return entry["id"]
        return min(entries, key=lambda entry: (entry.get("created") or 0,
                                               entry.get("updated") or 0))["id"]

    def _live(self, user_id: str) -> list[dict]:
        entries = [entry for entry in self._users.get(user_id, [])
                   if not entry.get("deleted")]
        if not entries:
            return entries
        # The main chat always stays on top; the side chats follow, newest
        # activity first.
        main = self._main_id(user_id, entries)
        entries.sort(key=lambda entry: (entry["id"] == main,
                                        entry.get("updated") or 0,
                                        entry.get("created") or 0),
                     reverse=True)
        return entries

    def _file(self, user_id: str) -> Path:
        return self.root / user_id / "chats.json"

    def _load(self) -> None:
        """Read every `users/<id>/chats.json` that exists.

        An unreadable file is recoverable state, not a configuration error:
        it starts empty, and the next page load makes a fresh chat.
        """
        try:
            folders = sorted(self.root.iterdir())
        except OSError:
            return
        for folder in folders:
            if not folder.is_dir():
                continue
            user_id = folder.name
            try:
                payload = json.loads((folder / "chats.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(payload, dict) and isinstance(payload.get("chats"), list):
                raw = payload["chats"]
            elif isinstance(payload, dict) and isinstance(payload.get("users"), dict):
                raw = payload["users"].get(user_id, [])
            else:
                continue
            if not isinstance(raw, list):
                continue
            kept = [_clean_entry(entry, user_id)
                    for entry in raw if isinstance(entry, dict)]
            live = [entry for entry in kept if entry and not entry["deleted"]]
            if live:
                main = self._main_id(user_id, live)
                for entry in live:
                    # Old files called the main chat "Main" or a placeholder:
                    # give it its one fixed name now.
                    if entry["id"] != main:
                        continue
                    if entry["source"] == "placeholder" or entry["title"] in ("", "Main"):
                        entry["title"] = MAIN_TITLE
                        entry["source"] = "user"
            self._users[user_id] = [entry for entry in kept if entry]

    def _save(self, user_id: str) -> None:
        path = self._file(user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": self.VERSION,
                   "chats": self._users.get(user_id, [])}
        temp = path.with_name(path.name + ".tmp")
        temp.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
        os.replace(temp, path)


def is_placeholder(title: str) -> bool:
    """Is this name one the placeholder maker would have produced?

    Used only to read a file written before `source` existed; a real title that
    happens to be two words from the lists is treated as a placeholder, which
    costs nothing because a generated name only ever replaces a placeholder.
    """
    words = (title or "").split()
    return len(words) == 2 and words[0] in ADJECTIVES and words[1] in NOUNS


def _clean_title(title: str | None) -> str:
    return " ".join(str(title or "").split())[:MAX_TITLE]


def _clean_entry(entry: dict, user_id: str) -> dict | None:
    """Normalise one stored chat, or drop it. A bad id is never guessed."""
    chat_id = str(entry.get("id") or "").strip().lower()
    if not CHAT_ID.match(chat_id) or owner_of(chat_id) != user_id:
        return None
    created = entry.get("created")
    updated = entry.get("updated")
    title = str(entry.get("title") or "")[:MAX_TITLE]
    source = entry.get("source")
    if source not in {"placeholder", "auto", "user"}:
        # A file written before `source` existed: a random phrase from the word
        # lists (or no title at all) is still the placeholder, anything else is
        # a name someone typed.
        source = "placeholder" if is_placeholder(title) else "user"
    return {
        "id": chat_id,
        "title": title,
        "source": source,
        "created": float(created) if isinstance(created, (int, float)) else 0.0,
        "updated": float(updated) if isinstance(updated, (int, float)) else 0.0,
        # Every entry this module keeps is either live or explicitly deleted;
        # a missing flag means the file was written before it existed.
        "deleted": entry.get("deleted") is True,
        # Set after a deleted chat's knowledge extraction has finished, so
        # the weekly cleanup may remove its files.
        "extracted": entry.get("extracted") is True,
    }
