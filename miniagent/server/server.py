"""HTTP transport for a Session.

The server exists for one reason: the conversation should survive the terminal
— and, because it is written to disk at the end of every turn, the process too.
Everything else follows from that split.

Two shapes of endpoint:

* **request/response** — `POST /turn`, `/attach`, … one short connection each.
  Commands are operations on the session, never a place where a reply is
  streamed back, so a dropped command connection cannot corrupt anything.
* **event stream** — `GET /events?since=N`, one long-lived SSE connection.
  Server-sent events are one-way, which is exactly the shape of the data: the
  agent talks, the client listens and sends commands on a separate connection.

There are two doors. The browser signs in with a cookie identifying one user,
and that user gets a `Session` of their own and therefore a conversation of
their own; the login page is a dummy picker until Google OAuth replaces it.
`agentctl` uses the bearer token minted at startup and written to
`.miniagent/server.json`, acting as the operator's conversation. The
token covers the whole surface, `run_python` included: the tools execute
arbitrary code in this workspace, so it is not decoration. Cookies are the
weaker credential by nature, so the server also answers only to `Host` names it
issued (DNS-rebinding guard) and sets `SameSite=Lax` on the cookie. None of
this is TLS: when a proxy terminates it, this process still speaks plain HTTP
on the LAN, and the registered Google redirect URI is what tells it the browser
is on HTTPS (so cookies get `Secure`).
"""

from __future__ import annotations

import argparse
import fcntl
import html
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
import time
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import oauth
from ..activity import TurnActivity
from ..agent.app import (
    BuiltAgent,
    build_agent,
    extract_provider_factory,
    subagent_provider_factory,
)
from .chats import ChatIndex, MAX_TITLE, owner_of
from ..agent.archive import Archive
from ..attachments import (
    DOC_MODES,
    MAX_TURN_FILES,
    MAX_TURN_IMAGES,
    AttachmentError,
    UploadStore,
    capabilities,
)
from ..attachments.limits import MAX_TEXT_BYTES
from ..agent.compaction import DEFAULT_CONTEXT_TOKENS, Compactor
from ..agent.context import append_live, user_line
from ..agent.scope import apply_user_scope
from ..agent.titling import suggest_title
from ..knowledge.checkpoint import CheckpointStore
from ..knowledge.prompt import compose_live
from ..knowledge.scopes import groups_for
from ..knowledge.service import KnowledgeService
from ..knowledge.store import KnowledgeStore
from ..knowledge.tools import bind_knowledge_tools
from ..records.store import RecordStore
from ..records.tools import bind_record_tools
from ..skills.registry import SKILLS_DIR
from ..skills.tools import bind_skill_tools, skill_catalog
from ..reminders.tools import bind_reminder_tool
from todo.api import TodoApi
from todo.service import TodoService
from todo.tools import bind_todo_tools
from ..config import (
    GROUP_ID,
    KNOWN_PROVIDERS,
    PROJECT_ROOT,
    USERS_DATA_ROOT,
    ConfigError,
    GroupSettings,
    PokerSettings,
    load_server_config,
)
from .conversation import Conversation, FileTranscriptStore, active_window
from .cron import Cron, parse_interval
from ..gmail.accounts import GmailAccounts
from ..gmail.api import GmailClient
from ..gmail.auth import (
    authorize_url as gmail_authorize_url,
    exchange as gmail_exchange,
    new_flow as gmail_new_flow,
    with_redirect as gmail_with_redirect,
)
from ..gmail.attachments import (
    content_disposition,
    read_attachment,
    safe_mime,
)
from ..gmail.manager import GmailManager
from ..gmail.queue import EmailQueue
from ..gmail.tools import bind_gmail_tools
from ..smb.tools import bind_smb_tools
from .knowledge_catchup import KnowledgeCatchup
from .knowledge_history import read_chat_history
from .user_prompt import prompt_extra
from ..gmail.service import (
    DEFAULT_INTERVAL as GMAIL_DEFAULT_INTERVAL,
    DEFAULT_MODEL_INTERVAL as GMAIL_MODEL_INTERVAL,
    EmailService,
    Notifier,
    build_default_records,
)
from ..gmail.state import GmailState
from ..gmail.triage import EmailTriager
from ..log import log, set_verbose
from ..agent.tokenizer import counter_for
from ..agent.providers import model_context
from .session import Session
from .users import COOKIE_NAME, USER_ID, LoginStore, SESSION_TTL, UserStore
from ..poker import PokerService
from ..poker.service import POKER_COOKIE_NAME, POKER_SESSION_TTL
from .onboarding import Onboarding
from .userdata import UserData
from .user_migration import migrate_legacy
from .push import PushSender, PushStore

RUNTIME_DIR = PROJECT_ROOT / ".miniagent"
# The web accounts live with the deployment config, not in runtime state.
USERS_PATH = PROJECT_ROOT / "config" / "users.json"
# The Gmail mailbox connect flow has its own state cookie and path, apart from
# the sign-in cookie, so the two OAuth round trips can never be confused.
GMAIL_STATE_COOKIE = "miniagent_gmail_oauth"
GMAIL_STATE_PATH = "/gmail/google"
# Sent after every successful Gmail connect, into the user's main chat.
GMAIL_CONNECTED_MESSAGE = (
    "Your email is fully connected. I can now help you with your Gmail."
)
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
WEB_INDEX = WEB_DIR / "index.html"
LOGIN_PAGE = WEB_DIR / "login.html"
LEGAL_PAGE = WEB_DIR / "legal.html"
VIEW_PAGE = WEB_DIR / "view.html"
# The one copy of the product name. The UI files carry this token where they
# show it -- tab title, header brand, login heading, install manifest -- and
# the server fills it in, so renaming the app is a one-line change.
APP_NAME = "Franky"
APP_NAME_TOKEN = "{{APP_NAME}}"
# The operator's own id: the bearer-token chat, never a web user.
OPERATOR_ID = "operator"


def _ui_text(name: str) -> str:
    """A UI file with the app name substituted in."""
    text = (WEB_DIR / name).read_text(encoding="utf-8")
    return text.replace(APP_NAME_TOKEN, APP_NAME)

# The trees the `/doc` routes serve. Personal documents live under
# `users/<username>/documents/` (linked as `/doc/u/...`), shared group
# documents under `groups/<group>/documents/` (linked as `/doc/g/<group>/...`),
# and shared project files under `projects/`.
PROJECTS_ROOT = PROJECT_ROOT / "projects"
DOC_PREFIX = "/doc/"
DOC_WRITE_EXTS = {".md", ".txt"}

# Built web pages: per-user static files under `users/<user>/pages/`, served at
# `/pages/<path>` so the agent can make an HTML page and the user opens it.
PAGES_PREFIX = "/pages/"
PAGES_MIME = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".pdf": "application/pdf",
}

# The Texas Hold'em POC game. Unlike the per-user `/pages` route this is a
# trusted project served to any signed-in user from a regular route, with no
# sandboxed CSP, so its relative asset URLs stay same-origin.
POKER_ROOT = PROJECT_ROOT / "projects" / "poker"
POKER_LOGIN_PAGE = POKER_ROOT / "login.html"
POKER_STATE_COOKIE = "miniagent_poker_oauth"
POKER_STATE_PATH = "/poker/login/google"


def _doc_scope(who: dict | None,
               users_root: Path = USERS_DATA_ROOT,
               groups: Iterable[GroupSettings] = ()) -> list[Path]:
    """The roots this identity may read and write under, or `None`.

    * operator bearer — shared projects, every user's documents, and every
      group's documents (including groups they are not in);
    * a user with `admin: true` — the same;
    * any other signed-in user — their own `users/<id>/documents/` folder
      plus the `documents/` folder of every group whose `users` list
      includes them;
    * anonymous — nothing (the routes answer `login_required` before this).
    """
    if who is None:
        return None
    if who.get("kind") == "operator" or who.get("admin") is True:
        roots = [PROJECTS_ROOT]
        try:
            roots.extend(child / "documents"
                         for child in sorted(users_root.iterdir())
                         if child.is_dir() and not child.name.startswith("_"))
            # Every group's documents folder, whether or not this identity
            # is a member: `groups/<key>/documents` on disk, plus any group
            # the config knows about even before its folder exists.
            groups_root = users_root.parent / "groups"
            roots.extend(child / "documents"
                         for child in sorted(groups_root.iterdir())
                         if child.is_dir())
            roots.extend(groups_root / group.key / "documents"
                         for group in groups)
        except OSError:
            pass
        return roots
    if who.get("id"):
        user_id = str(who["id"])
        roots = [users_root / user_id / "documents"]
        for group in groups_for(user_id, groups):
            roots.append(users_root.parent / "groups" / group.key / "documents")
        return roots
    return None


def _resolve_alias_doc(tail: str, user_id: str,
                       users_root: Path) -> Path | None:
    """Map a decoded `/doc/u/...` or `/doc/g/<group>/...` tail to a file.

    `/doc/u/<path>` is the signed-in user's `users/<id>/documents/<path>` and
    `/doc/g/<group>/<path>` is `groups/<group>/documents/<path>`. The caller's
    scope check still decides whether this identity may read the file.
    """
    if tail.startswith("u/"):
        if not USER_ID.match(str(user_id or "")):
            return None
        base = users_root / user_id / "documents"
        rest = tail[2:]
    elif tail.startswith("g/"):
        parts = tail[2:].split("/", 1)
        if len(parts) != 2 or not GROUP_ID.match(parts[0]):
            return None
        base = users_root.parent / "groups" / parts[0] / "documents"
        rest = parts[1]
    else:
        return None
    if not rest or rest.startswith("/"):
        return None
    base_resolved = base.resolve()
    candidate = (base_resolved / rest).resolve()
    if candidate == base_resolved or not candidate.is_relative_to(base_resolved):
        return None
    return candidate


def _resolve_doc_path(relative: str) -> Path | None:
    """Map a plain `/doc/<relative-path>` tail to a concrete file, or `None`.

    Used for `projects/...` paths. `/doc/u/...` and `/doc/g/...` go through
    `_resolve_alias_doc` first. The tail is unescaped once (browsers send
    `%2F` for `/`, so a double unescape would let an encoded `%252e%252e`
    become a real `..`), refuses absolute and empty tails, then resolves
    against the repo root and checks the result with `is_relative_to`.
    Resolution follows symlinks, so a link pointing outside a root fails the
    containment check too.
    """
    if not relative or relative.startswith("/"):
        return None
    tail = unquote(relative)
    if not tail or tail.startswith("/"):
        return None
    candidate = (PROJECT_ROOT / tail).resolve()
    if candidate == PROJECT_ROOT or not candidate.is_relative_to(PROJECT_ROOT):
        return None
    return candidate
# Static files the page is allowed to ask for. An allowlist, not a directory
# walk: there is no path from a request to a file it does not name here.
WEB_ASSETS = {
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/markdown.js": ("markdown.js", "text/javascript; charset=utf-8"),
    "/view.js": ("view.js", "text/javascript; charset=utf-8"),
    # The viewer core both /view and the chat overlay draw through.
    "/docview.js": ("docview.js", "text/javascript; charset=utf-8"),
    # The chat list drawer: which chats this user has, and their names.
    "/chatlist.js": ("chatlist.js", "text/javascript; charset=utf-8"),
    # The to-do widget in the chat drawer, wired to /api/todo/*.
    "/todo.js": ("todo.js", "text/javascript; charset=utf-8"),
    # The installed-app trio. The manifest and icons are what make the page
    # installable; `sw.js` is served from the root so its scope is the whole
    # site (a worker under `/icons/` would only control that folder).
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    # The document viewer's shell. `/view/<id>` is templated per document and
    # served by the route below; this entry only lets the precache list a
    # static copy of the page (its tokens unfilled) for offline fallback.
    "/view.html": ("view.html", "text/html; charset=utf-8"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
    # The browser-tab icon. It is listed here as well as linked from the pages,
    # because `favicon.ico` is the name a browser asks for unprompted.
    "/favicon.ico": ("favicon.ico", "image/x-icon"),
}
HEARTBEAT = 15.0  # SSE comment interval; also how fast a dead peer is noticed

# How many archived segments one scroll-back request may return. The page asks
# for a few at a time; the cap is what keeps a hand-written query from
# returning a year of conversation in one response.
MAX_HISTORY_SEGMENTS = 20

# Body caps. A turn carries text and image ids; an upload is the one request
# that carries bytes, and base64 costs about a third more than the file itself.
BODY_LIMIT = 1_000_000
# base64 costs ~4/3, and a 40 MB document cap needs room for that plus
# the JSON wrapper: 40 * 4/3 ~ 53.3 MB, rounded up.
UPLOAD_LIMIT = 56_000_000


class _TooLarge(Exception):
    """The request body is bigger than its route allows."""


_UNSET = object()


@dataclass
class Chat:
    """One user's conversation and the uploads that conversation can name."""

    session: Session
    uploads: UploadStore


class ChatRegistry:
    """One `Chat` per user, built the first time that user is seen.

    The agent is not shared: its `messages` list *is* the conversation, and its
    `on_event` is wired to that chat's event bus. Everything expensive (config,
    transcript, upload index) is therefore per user, created behind this lock
    so two tabs opening at once cannot race into two sessions.
    """

    def __init__(self, build: Callable[[str], Chat]) -> None:
        self._build = build
        self._lock = threading.Lock()
        self._chats: dict[str, Chat] = {}

    def add(self, chat_id: str, chat: Chat) -> None:
        with self._lock:
            self._chats[chat_id] = chat

    def peek(self, chat_id: str) -> Chat | None:
        """The chat if this process already built it, without building it."""
        with self._lock:
            return self._chats.get(chat_id)

    def drop(self, chat_id: str) -> None:
        """Forget a chat the user deleted, and hang up on anyone watching it.

        Its files stay on disk (the list only hides it), so this releases the
        agent and stops its stream; nothing is read back from it.
        """
        with self._lock:
            chat = self._chats.pop(chat_id, None)
        if chat is not None:
            chat.session.begin_shutdown()
            chat.session.events.close_subscribers()

    def get(self, chat_id: str) -> Chat:
        with self._lock:
            chat = self._chats.get(chat_id)
            if chat is None:
                chat = self._build(chat_id)
                self._chats[chat_id] = chat
            return chat

    def snapshot(self) -> list[Chat]:
        with self._lock:
            return list(self._chats.values())

    def busy(self) -> bool:
        return any(chat.session.busy for chat in self.snapshot())

    def begin_shutdown(self) -> None:
        for chat in self.snapshot():
            chat.session.begin_shutdown()

    def close(self) -> None:
        for chat in self.snapshot():
            chat.session.close()


class Runtime:
    """The small files a second process needs to find and trust the server."""

    def __init__(self, directory: Path | str = RUNTIME_DIR) -> None:
        self.dir = Path(directory)

    @property
    def info_path(self) -> Path:
        return self.dir / "server.json"

    @property
    def pid_path(self) -> Path:
        return self.dir / "server.pid"

    def claim(self):
        """Take the single-instance lock, or fail because another server has it.

        `flock` is released by the kernel when the process dies, including on
        SIGKILL, so a crashed server never blocks the next start.
        """
        self.dir.mkdir(parents=True, exist_ok=True)
        handle = open(self.pid_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError(f"another server holds {self.pid_path}") from None
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n")
        handle.flush()
        return handle

    def write_info(self, **fields) -> None:
        path = self.info_path
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps(fields, indent=2).encode("utf-8"))
        finally:
            os.close(fd)
        os.chmod(path, 0o600)  # the mode above only applies to a fresh file

    def clear(self) -> None:
        self.info_path.unlink(missing_ok=True)


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    chats: ChatRegistry
    chats_index: ChatIndex
    userdata: UserData
    # Configured `knowledge.groups`, so /doc scope can grant members the
    # documents folders of the groups they belong to.
    knowledge_groups: tuple[GroupSettings, ...] = ()
    users: UserStore
    logins: LoginStore
    pushes: PushStore
    push_sender: PushSender
    token: str
    verbose: bool
    allowed_hosts: set[str] | None = None
    # True when the browser-facing scheme is HTTPS, which is not something this
    # process can observe about itself behind a proxy: it follows the Google
    # redirect URI. See `Handler._cookie_secure`.
    secure_cookies: bool = False
    # `/pages/<path>` is on unless config/server.json turns it off.
    pages_enabled: bool = True
    # `None` means this server was started without a Google client: no Google
    # door, so `/login` keeps its demo picker.
    google: oauth.Client | None = None

    def stop(self, now: bool = False) -> None:
        # Graceful by default: a turn in flight is allowed to finish, because
        # there is nothing to abort it with and a half turn is not resumable.
        if not now:
            for chat in self.chats.snapshot():
                chat.session.wait_idle(120)
        self.shutdown()

    def reload(self) -> None:
        """Restart in place so code changes on disk take effect.

        Like `stop`, a turn in flight is allowed to finish first; then the
        process re-execs itself with the same argv and environment. Cookie
        sessions and transcripts live on disk, so a signed-in page and the
        conversation both survive the swap. The response is flushed by the
        caller before this runs, so the page sees a 200 before the socket
        closes.
        """
        for chat in self.chats.snapshot():
            chat.session.wait_idle(120)
        self.shutdown()
        # Replace this process with a fresh copy of itself. The server is
        # normally started as a module (`python3 -m miniagent.server`), and the
        # relative imports inside the package only resolve that way — so the
        # re-exec must use `-m miniagent.server`, not the raw argv (which, under
        # `-m`, is the file path and would run server.py as a script and crash
        # on `from . import oauth`). `execv` does not return; if it somehow
        # does, exit rather than run on half-replaced.
        os.execv(sys.executable, [sys.executable, "-m", "miniagent.server"])


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # no chunking; SSE ends when the socket does
    server_version = "miniagent/0.1"

    # -- plumbing ----------------------------------------------------------- #

    def log_message(self, fmt: str, *args) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    @property
    def chat(self) -> Chat:
        """The chat this request acts on; only reached after a check."""
        who = self._identity()
        if who is None:  # pragma: no cover - every route checks first
            raise RuntimeError("no identity for this request")
        return self.server.chats.get(self._chat_id(who["id"]))  # type: ignore[attr-defined]

    def _chat_id(self, user_id: str) -> str:
        """Which of this user's chats the request means.

        The chat is named by the `chat` query parameter, so one user can keep
        several chats open in several tabs and a reload lands back in the same
        one. An unknown or missing id falls back to the most recently used
        chat, which is what the page gets on a fresh visit. A chat id from
        another user is never looked up: only this user's list is consulted.
        """
        wanted = self._wanted_chat()
        entries = self.server.chats_index.list(user_id)  # type: ignore[attr-defined]
        if wanted and any(entry["id"] == wanted for entry in entries):
            return wanted
        return entries[0]["id"]

    def _wanted_chat(self) -> str | None:
        """The `chat` query value, or None when the request names no chat.

        `parse_qs` drops a blank value, so `?chat=` and `?chat` both arrive as
        an empty list — and every request without a chat (the page's first
        `/status`, a bare `/transcript`) has no key at all. Reading `[0]`
        unchecked crashed those requests.
        """
        try:
            values = parse_qs(urlsplit(self.path).query).get("chat") or []
        except ValueError:
            return None
        wanted = (values[0] if values else "").strip().lower()
        return wanted or None

    @property
    def session(self) -> Session:
        return self.chat.session

    @property
    def uploads(self) -> UploadStore:
        return self.chat.uploads

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _no_content(self) -> None:
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _bearer(self) -> bool:
        """The operator credential. Always required for `/shutdown`, even
        with `--no-auth`: anyone who can load the page can use the agent, but
        only someone holding the file can take the server down."""
        header = self.headers.get("Authorization") or ""
        return secrets.compare_digest(header, f"Bearer {self.server.token}")  # type: ignore[attr-defined]

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except CookieError:
            return None
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _cookie_token(self) -> str | None:
        return self._cookie(COOKIE_NAME)

    def _cookie_secure(self) -> str:
        """`; Secure` when the browser reaches this server over HTTPS.

        This process never terminates TLS, so it cannot see the scheme; the
        registered redirect URI says how the browser got here, and `Secure`
        keeps the cookie off the plain-HTTP hop behind the proxy. On a pure
        LAN deployment (no proxy, no Google HTTPS URI) the attribute is left
        off, because a plain-HTTP browser would then refuse the cookie.
        """
        return "; Secure" if getattr(self.server, "secure_cookies", False) else ""

    def _set_cookie(self, token: str) -> None:
        # HttpOnly so page script cannot read it, SameSite=Lax so a cross-site
        # POST does not carry it, Secure when there is TLS in front.
        self.send_response(303)
        self.send_header("Set-Cookie",
                         f"{COOKIE_NAME}={token}; Path=/; Max-Age={SESSION_TTL}; "
                         f"HttpOnly; SameSite=Lax{self._cookie_secure()}")
        self.send_header("Location", "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _clear_cookie(self) -> None:
        self.send_response(204)
        self.send_header("Set-Cookie",
                         f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; "
                         f"SameSite=Lax{self._cookie_secure()}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _identity(self) -> dict | None:
        """Who this request acts as: the operator for a bearer token, else the
        user named by the login cookie, else nobody.

        Cached on the handler because one request is one connection here
        (`HTTP/1.0`), and every route would otherwise re-read the store.
        """
        cached = getattr(self, "_who", _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        who: dict | None = None
        if self._bearer():
            who = {"id": OPERATOR_ID, "name": "operator", "kind": "operator"}
        else:
            token = self._cookie_token()
            user_id = self.server.logins.user_id(token) if token else None  # type: ignore[attr-defined]
            user = self.server.users.get(user_id) if user_id else None  # type: ignore[attr-defined]
            if user is not None:
                who = {**user, "kind": "user"}
        self._who = who
        return who

    def _operator(self) -> bool:
        who = self._identity()
        return bool(who and who.get("kind") == "operator")

    def _is_admin(self, who: dict | None = None) -> bool:
        """The operator bearer, or a signed-in user flagged `admin: true`."""
        who = self._identity() if who is None else who
        return bool(who and (who.get("kind") == "operator"
                             or who.get("admin") is True))

    def _login_required(self) -> None:
        self._json(401, {"error": "login_required", "login": "/login"})

    def _body(self, limit: int = BODY_LIMIT) -> dict | None:
        """Read a JSON object body; `None` means the client sent junk.

        Raises `_TooLarge` rather than reading an oversized body, so the caller
        can answer 413 and the connection never buffers the whole thing.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if length <= 0:
            return {}
        if length > limit:
            raise _TooLarge(f"body over {limit} bytes")
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return None
        return body if isinstance(body, dict) else None

    def _form(self, limit: int = BODY_LIMIT) -> dict[str, list[str]]:
        """Read an `application/x-www-form-urlencoded` body (the login form)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        if length > limit:
            raise _TooLarge(f"body over {limit} bytes")
        raw = self.rfile.read(length)
        return parse_qs(raw.decode("utf-8", "replace"))

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _redirect_with_cookie(self, location: str, cookie: str) -> None:
        self.send_response(303)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _login(self) -> None:
        """The picker posted: mint a session token for that user.

        A cookie naming a user no longer in the store is ignored by
        `_identity`, so deleting a user here is also how an account is locked
        out — no separate revocation list to keep in step.
        """
        # With Google configured the picker is closed outright: any row here
        # would be a passwordless door into the agent, which is what Google
        # sign-in exists to replace. The form is not rendered either.
        if self.server.google is not None:  # type: ignore[attr-defined]
            return self._redirect("/login")
        try:
            form = self._form()
        except _TooLarge as exc:
            return self._json(413, {"error": "too_large", "message": str(exc)})
        wanted = (form.get("user") or [""])[0]
        user = self.server.users.get(wanted)  # type: ignore[attr-defined]
        if user is None:
            return self._redirect("/login")
        old = self._cookie_token()
        if old:
            self.server.logins.drop(old)  # type: ignore[attr-defined]
        onboarding = getattr(self.server, "onboarding", None)
        if onboarding is not None:
            onboarding.on_sign_in(user)
        self.server.userdata.ensure(user["id"])  # type: ignore[attr-defined]
        self._set_cookie(self.server.logins.create(user["id"]))  # type: ignore[attr-defined]

    def _logout(self) -> None:
        self.server.logins.drop(self._cookie_token())  # type: ignore[attr-defined]
        self._clear_cookie()

    # -- Google sign-in ------------------------------------------------------ #

    def _google(self, url) -> None:
        """`/login/google`: start the flow, or finish it.

        One route for both because that is the single URI registered with
        Google, and Google matches it exactly. Arriving with no query starts
        the flow; arriving with Google's `code`/`error` finishes it.
        """
        client = self.server.google  # type: ignore[attr-defined]
        if client is None:
            return self._redirect("/login")
        # The registered URI names the host Google will send the browser back
        # to, so a page served under another name cannot use it: the callback
        # would land on the wrong machine. Compare names, not `host:port`: a
        # proxy forwards `Host` without the port this process bound (or with
        # `:443`), and the name is the part Google registered.
        seen = _PORT_SUFFIX.sub("", (self.headers.get("Host") or "").strip().lower())
        wanted = _PORT_SUFFIX.sub("", client.host)
        if wanted and seen != wanted:
            return self._json(400, {
                "error": "wrong_host_for_google",
                "message": f"Google sign-in is registered for {client.host}; "
                           f"open {client.origin}/login there",
            })
        query = parse_qs(url.query)
        if "code" in query or "error" in query:
            return self._google_callback(client, query)
        return self._google_start(client)

    def _google_start(self, client: oauth.Client) -> None:
        """Send the browser to Google, remembering what has to match on return."""
        state = oauth.new_state()
        verifier = oauth.new_verifier()
        cookie = (f"{oauth.STATE_COOKIE}={state}.{verifier}; "
                  f"Path={oauth.STATE_PATH}; Max-Age={oauth.STATE_TTL}; "
                  f"HttpOnly; SameSite=Lax{self._cookie_secure()}")
        self._redirect_with_cookie(
            oauth.authorize_url(client, state, verifier), cookie
        )

    def _google_callback(self, client: oauth.Client,
                         query: dict[str, list[str]]) -> None:
        """Google sent the browser back: check it is ours, then trade the code."""
        issued = self._cookie(oauth.STATE_COOKIE) or ""
        state = (query.get("state") or [""])[0]
        issued_state, _, verifier = issued.partition(".")
        # `state` proves the callback answered a flow this browser started;
        # the verifier proves the code is being redeemed by the same browser
        # that received it. Both, or the code could be replayed by anyone
        # who read it off the wire.
        if not (state and verifier and issued_state
                and secrets.compare_digest(issued_state, state)):
            return self._google_failed(
                "the sign-in link is stale or was not started here"
            )
        error = (query.get("error") or [""])[0]
        if error:
            return self._google_failed(
                (query.get("error_description") or [error])[0]
            )
        code = (query.get("code") or [""])[0]
        if not code:
            return self._google_failed("Google returned no code")
        try:
            tokens = oauth.exchange(client, code, verifier)
            profile = oauth.userinfo(str(tokens.get("access_token") or ""))
            who = oauth.identity(profile)
            # An identity may enter an account this server already has; it may
            # not make one. `resolve` tries Google's `sub`, then the verified
            # email, and `None` means this person is not on the list — a
            # refusal, not an empty new chat, and nothing gets written.
            users = self.server.users  # type: ignore[attr-defined]
            known = users.resolve(who["provider"], who["subject"], who["email"],
                                  bool(profile.get("email_verified")))
            if known is None:
                return self._google_no_account(who, profile)
            # The id in `users.json` stays the key: it names the transcript and
            # their data folder, so it does not move when the sign-in
            # method does. `upsert` records the `sub` beside it, and the next
            # sign-in then needs no email match at all.
            who["id"] = known["id"]
            user = users.upsert(who)
            onboarding = getattr(self.server, "onboarding", None)
            if onboarding is not None:
                onboarding.on_sign_in(user)
            self.server.userdata.ensure(user["id"])  # type: ignore[attr-defined]
        except (oauth.OAuthError, ConfigError, ValueError) as exc:
            return self._google_failed(str(exc))
        old = self._cookie_token()
        if old:
            self.server.logins.drop(old)  # type: ignore[attr-defined]
        # The same cookie the picker would have set: from here on the request
        # is that account, and its id (`sub`) is where its transcript lives.
        self._set_cookie(self.server.logins.create(user["id"]))  # type: ignore[attr-defined]

    def _google_no_account(self, who: dict, profile: dict) -> None:
        """The Google account is not on `users.json`: refuse the agent, and
        offer poker when it is open.

        No agent cookie is set here, so the caller cannot enter the agent.
        When poker is on, the same Google sign-in makes a poker-only player
        and sets the `/poker` cookie before the refusal page is shown, so the
        link in it opens poker without a second sign-in.
        """
        service = getattr(self.server, "poker", None)
        extra = ""
        cookies: tuple[str, ...] = ()
        if service is not None and service.enabled:
            try:
                player = service.player_from_google(
                    who, bool(profile.get("email_verified")))
                token = service.create_session(str(player["id"]))
            except ValueError:
                pass
            else:
                cookies = (
                    f"{POKER_COOKIE_NAME}={token}; Path=/poker; "
                    f"Max-Age={POKER_SESSION_TTL}; HttpOnly; SameSite=Lax"
                    f"{self._cookie_secure()}",
                )
                extra = (
                    "<p>Not authorized to use "
                    f"{html.escape(APP_NAME)}, care to play some poker?</p>"
                    '<p><a href="/poker/">Play poker</a></p>'
                )
        return self._google_failed(
            "you are authenticated, but you do not have an account on "
            "this server. Access denied",
            extra=extra,
            cookies=cookies,
        )

    # -- Gmail mailbox connect ---------------------------------------------- #

    def _gmail(self, url) -> None:
        """`/gmail/google`: let the signed-in user grant read-only Gmail access.

        Each user connects their own mailbox; the token is stored under that
        user's id in `users/<user>/gmail/token.json`. The redirect URI is
        `/gmail/google` beside the login URI, so the Google console must list
        both. The flow binds the user id to the OAuth state, so a callback can
        only save the token for the person who started it.
        """
        client = getattr(self.server, "gmail_client", None)
        accounts = getattr(self.server, "gmail_accounts", None)
        if client is None or accounts is None:
            return self._json(404, {
                "error": "gmail_not_configured",
                "message": "no Google client is configured for the Gmail mailbox",
            })
        who = self._identity()
        if who is None:
            return self._login_required()
        seen = _PORT_SUFFIX.sub("", (self.headers.get("Host") or "").strip().lower())
        wanted = _PORT_SUFFIX.sub("", client.host)
        if wanted and seen != wanted:
            return self._json(400, {
                "error": "wrong_host_for_gmail",
                "message": f"Gmail connect is registered for {client.host}; "
                           f"open {client.origin}/gmail/google there",
            })
        query = parse_qs(url.query)
        if "code" in query or "error" in query:
            return self._gmail_callback(client, accounts, query)
        return self._gmail_start(client, str(who.get("id") or ""))

    def _gmail_start(self, client: oauth.Client, user_id: str) -> None:
        state, verifier = gmail_new_flow()
        now = time.time()
        lock = getattr(self.server, "gmail_flows_lock")
        flows = getattr(self.server, "gmail_flows")
        with lock:
            for key in [k for k, item in flows.items()
                        if float(item.get("expires") or 0) <= now]:
                flows.pop(key, None)
            flows[state] = {"user": user_id, "verifier": verifier,
                            "expires": now + oauth.STATE_TTL}
        cookie = (f"{GMAIL_STATE_COOKIE}={state}.{verifier}; "
                  f"Path={GMAIL_STATE_PATH}; Max-Age={oauth.STATE_TTL}; "
                  f"HttpOnly; SameSite=Lax{self._cookie_secure()}")
        self._redirect_with_cookie(
            gmail_authorize_url(client, client.redirect_uri, state, verifier),
            cookie,
        )

    def _gmail_callback(self, client: oauth.Client, accounts: GmailAccounts,
                        query: dict[str, list[str]]) -> None:
        issued = self._cookie(GMAIL_STATE_COOKIE) or ""
        state = (query.get("state") or [""])[0]
        issued_state, _, issued_verifier = issued.partition(".")
        lock = getattr(self.server, "gmail_flows_lock")
        flows = getattr(self.server, "gmail_flows")
        with lock:
            flow = flows.pop(state, None)
        if not (state and flow and issued_state and issued_verifier
                and secrets.compare_digest(issued_state, state)
                and secrets.compare_digest(str(flow.get("verifier") or ""),
                                           issued_verifier)
                and float(flow.get("expires") or 0) > time.time()):
            return self._json(400, {
                "error": "gmail_connect_stale",
                "message": "the connect link is stale or was not started here",
            })
        user_id = str(flow.get("user") or "")
        who = self._identity() or {}
        if not user_id or str(who.get("id") or "") != user_id:
            return self._json(400, {
                "error": "gmail_connect_user_changed",
                "message": "sign-in changed during the Gmail connect flow",
            })
        error = (query.get("error") or [""])[0]
        if error:
            return self._json(400, {
                "error": "gmail_connect_refused",
                "message": (query.get("error_description") or [error])[0],
            })
        code = (query.get("code") or [""])[0]
        if not code:
            return self._json(400, {"error": "gmail_connect_failed",
                                    "message": "Google returned no code"})
        try:
            granted = gmail_exchange(client, client.redirect_uri, code, issued_verifier)
            email = ""
            try:
                profile = oauth.userinfo(str(granted.get("access_token") or ""))
                email = str(profile.get("email") or "")
            except oauth.OAuthError:
                email = ""
            accounts.store(user_id).save(granted, email)
        except (oauth.OAuthError, ConfigError, ValueError) as exc:
            return self._json(400, {"error": "gmail_connect_failed",
                                    "message": str(exc)})
        manager = getattr(self.server, "email_manager", None)
        if manager is not None:
            manager.start_user(user_id)
        onboarding = getattr(self.server, "onboarding", None)
        if onboarding is not None:
            onboarding.cancel_gmail_reminder(user_id)
        self._notify_gmail_connected(user_id)
        self._redirect("/")

    def _notify_gmail_connected(self, user_id: str) -> None:
        """Tell the user their mailbox is connected, after every connect."""
        try:
            index = self.server.chats_index  # type: ignore[attr-defined]
            chat_id = (index.main_id(user_id)
                       or index.list(user_id)[0]["id"])
            chat = self.server.chats.get(chat_id)  # type: ignore[attr-defined]
            result = chat.session.say(GMAIL_CONNECTED_MESSAGE,
                                      stop_reason="scheduled")
            if not result.get("ok"):
                log(f"gmail: connected notice not delivered for {user_id}: "
                    f"{result.get('message')}")
        except Exception as exc:  # noqa: BLE001 - connect must not fail on a message
            log(f"gmail: connected notice failed for {user_id}: "
                f"{type(exc).__name__}: {exc}")

    def _gmail_status(self) -> None:
        who = self._identity() or {}
        accounts = getattr(self.server, "gmail_accounts", None)
        if accounts is None or getattr(self.server, "gmail_client", None) is None:
            return self._json(200, {"configured": False, "connected": False,
                                    "email": ""})
        try:
            status = accounts.status(str(who.get("id") or ""))
        except ValueError:
            return self._json(400, {"error": "bad_user"})
        return self._json(200, status)

    def _gmail_attachment(self, key: str) -> None:
        """One saved email attachment, downloaded as a file of its own.

        Only the signed-in user's own folder is searched, so a key from
        another user's mailbox cannot be reached.
        """
        who = self._identity() or {}
        root = getattr(self.server, "userdata", None)
        if root is None:
            return self._json(404, {"error": "not_found",
                                    "path": "/gmail/attachment"})
        entry = read_attachment(
            root.gmail(str(who.get("id") or "")) / "attachments", key)
        if entry is None:
            return self._json(404, {"error": "not_found",
                                    "path": "/gmail/attachment"})
        path, name, mime = entry
        try:
            body = path.read_bytes()
        except OSError:
            return self._json(404, {"error": "not_found",
                                    "path": "/gmail/attachment"})
        self.send_response(200)
        self.send_header("Content-Type", safe_mime(mime))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Disposition", content_disposition(name))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _pages_get(self, tail: str) -> None:
        """One built web page or asset from the signed-in user's `pages/`.

        The tail is unescaped once and must stay inside that user's folder;
        the route is served only to the owner. HTML runs in a sandboxed
        origin, so page scripts cannot use the signed-in cookie.
        """
        if not getattr(self.server, "pages_enabled", True):
            return self._json(404, {"error": "not_found", "path": "/pages"})
        who = self._identity() or {}
        root = getattr(self.server, "userdata", None)
        if root is None:
            return self._json(404, {"error": "not_found", "path": "/pages"})
        try:
            base = root.pages(str(who.get("id") or "")).resolve()
        except (OSError, ValueError):
            return self._json(404, {"error": "not_found", "path": "/pages"})
        relative = unquote(tail.lstrip("/")) or "index.html"
        if relative.startswith("/") or ".." in Path(relative).parts:
            return self._json(404, {"error": "not_found", "path": "/pages"})
        target = (base / relative).resolve()
        if target != base and not target.is_relative_to(base):
            return self._json(404, {"error": "not_found", "path": "/pages"})
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            return self._json(404, {"error": "not_found", "path": "/pages"})
        try:
            body = target.read_bytes()
        except OSError:
            return self._json(404, {"error": "not_found", "path": "/pages"})
        mime = PAGES_MIME.get(target.suffix.lower(),
                              "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if mime.startswith("text/html"):
            # Opaque origin: scripts may run and forms may submit, but page
            # code cannot read the signed-in cookie or call same-origin APIs.
            self.send_header(
                "Content-Security-Policy",
                "sandbox allow-scripts allow-forms allow-modals allow-popups",
            )
        self.end_headers()
        self.wfile.write(body)

    # -- todo lists: REST API for the chat-drawer widget ------------------- #

    def _todo_call(self, method: str, url, *, body: dict | None = None) -> None:
        """Dispatch /api/todo/* for the signed-in user only.

        The user id comes from the session cookie or the operator bearer,
        never from the request body.
        """
        who = self._identity()
        if who is None:
            return self._login_required()
        user_id = str(who.get("id") or "")
        if not user_id:
            return self._login_required()
        api = getattr(self.server, "todo_api", None)
        if api is None:
            if not getattr(self.server, "todo_enabled", True):
                return self._json(404, {"error": "not_found", "path": url.path})
            api = TodoApi()
            self.server.todo_api = api  # type: ignore[attr-defined]
        query = parse_qs(url.query)
        code, payload = api.handle(user_id, method, url.path, query, body)
        return self._json(code, payload)

    # -- multiplayer poker: poker-only identity and API -------------------- #

    def _poker_identity(self) -> dict | None:
        """The poker player for this request.

        A poker-only Google cookie wins. Otherwise a normal signed-in agent
        user (`config/users.json`) also plays; the first visit adds their
        `poker_player.json` row. A poker-only player never needs an agent
        account.
        """
        cached = getattr(self, "_poker_who", _UNSET)
        if cached is not _UNSET:
            return cached  # type: ignore[return-value]
        service = self.server.poker  # type: ignore[attr-defined]
        player = None
        if service.enabled:
            token = self._cookie(POKER_COOKIE_NAME)
            player = service.player_from_token(token) if token else None
            if player is None:
                who = self._identity()
                if who is not None and who.get("kind") == "user":
                    player = service.player_from_user(who)
        self._poker_who = player
        return player

    def _poker_enabled(self) -> bool:
        return bool(self.server.poker.enabled)  # type: ignore[attr-defined]

    def _poker_login_page(self) -> None:
        """Public landing for poker: explains the Google door for people who
        have no agent account. No CSS framework, no script."""
        try:
            page = POKER_LOGIN_PAGE.read_text(encoding="utf-8")
        except OSError:
            return self._json(404, {"error": "not_found", "path": "/poker/login"})
        service = self.server.poker  # type: ignore[attr-defined]
        client = service.google_client(self.server.google)  # type: ignore[attr-defined]
        if not service.enabled:
            body_text = "<p>Poker is turned off on this server.</p>"
        elif client is not None:
            body_text = ('<a class="btn" href="/poker/login/google">'
                         'Continue with Google</a>'
                         '<p class="note">No agent account is needed. '
                         'Signing in only creates your poker player and '
                         'balance.</p>')
        else:
            body_text = ('<p>Google sign-in is not configured on this server. '
                         'Sign in at <a href="/login">/login</a> to play.</p>')
        body = page.replace("{{BODY}}", body_text).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _poker_google(self, url) -> None:
        """`/poker/login/google`: the poker-only Google sign-in.

        It creates a cookie valid only under `/poker`, so a visitor without a
        `users.json` account can play poker and still cannot enter the agent.
        """
        service = self.server.poker  # type: ignore[attr-defined]
        client = service.google_client(self.server.google)  # type: ignore[attr-defined]
        if client is None:
            return self._json(503, {
                "error": "poker_login_unavailable",
                "message": "Google sign-in is not configured on this server",
            })
        seen = _PORT_SUFFIX.sub("", (self.headers.get("Host") or "").strip().lower())
        wanted = _PORT_SUFFIX.sub("", client.host)
        if wanted and seen != wanted:
            return self._json(400, {
                "error": "wrong_host_for_google",
                "message": f"Google sign-in is registered for {client.host}",
            })
        query = parse_qs(url.query)
        if "code" in query or "error" in query:
            return self._poker_google_callback(service, client, query)
        state = oauth.new_state()
        verifier = oauth.new_verifier()
        cookie = (f"{POKER_STATE_COOKIE}={state}.{verifier}; "
                  f"Path={POKER_STATE_PATH}; Max-Age={oauth.STATE_TTL}; "
                  f"HttpOnly; SameSite=Lax{self._cookie_secure()}")
        self._redirect_with_cookie(
            oauth.authorize_url(client, state, verifier), cookie)

    def _poker_google_callback(self, service, client: oauth.Client,
                               query: dict[str, list[str]]) -> None:
        issued = self._cookie(POKER_STATE_COOKIE) or ""
        state = (query.get("state") or [""])[0]
        issued_state, _, verifier = issued.partition(".")
        if not (state and verifier and issued_state
                and secrets.compare_digest(issued_state, state)):
            return self._google_failed(
                "the sign-in link is stale or was not started here")
        error = (query.get("error") or [""])[0]
        if error:
            return self._google_failed(
                (query.get("error_description") or [error])[0])
        code = (query.get("code") or [""])[0]
        if not code:
            return self._google_failed("Google returned no code")
        try:
            tokens = oauth.exchange(client, code, verifier)
            profile = oauth.userinfo(str(tokens.get("access_token") or ""))
            identity = oauth.identity(profile)
            player = service.player_from_google(
                identity, bool(profile.get("email_verified")))
        except (oauth.OAuthError, ConfigError, ValueError) as exc:
            return self._google_failed(str(exc))
        token = service.create_session(str(player["id"]))
        self.send_response(303)
        self.send_header(
            "Set-Cookie",
            f"{POKER_COOKIE_NAME}={token}; Path=/poker; "
            f"Max-Age={POKER_SESSION_TTL}; HttpOnly; SameSite=Lax"
            f"{self._cookie_secure()}")
        self.send_header("Location", "/poker/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _poker_api_get(self, url) -> None:
        player = self._poker_identity()
        if player is None:
            return self._login_required()
        if url.path in ("/poker/api/me", "/poker/api/state"):
            view = self.server.poker.view(player)  # type: ignore[attr-defined]
            view["google_login"] = bool(self.server.poker.google_client(  # type: ignore[attr-defined]
                self.server.google))  # type: ignore[attr-defined]
            return self._json(200, view)
        return self._json(404, {"error": "not_found", "path": url.path})

    def _poker_api_post(self, route: str) -> None:
        player = self._poker_identity()
        if player is None:
            return self._login_required()
        service = self.server.poker  # type: ignore[attr-defined]
        if route == "/poker/api/logout":
            service.drop_session(self._cookie(POKER_COOKIE_NAME))
            self.send_response(204)
            self.send_header(
                "Set-Cookie",
                f"{POKER_COOKIE_NAME}=; Path=/poker; Max-Age=0; "
                f"HttpOnly; SameSite=Lax{self._cookie_secure()}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            body = self._body()
        except _TooLarge as exc:
            return self._json(413, {"error": "too_large", "message": str(exc)})
        if body is None:
            return self._json(400, {"error": "bad_json"})
        player_id = str(player["id"])
        if route == "/poker/api/join":
            result = service.join(player_id)
        elif route == "/poker/api/leave":
            result = service.leave(player_id)
        elif route == "/poker/api/action":
            kind = body.get("action")
            if kind not in ("fold", "check", "call", "raise"):
                return self._json(400, {"error": "bad_action",
                                        "message": "unknown action"})
            action = {"action": kind}
            if kind == "raise":
                action["amount"] = body.get("amount")
            result = service.act(player_id, action)
        else:
            return self._json(404, {"error": "not_found", "path": route})
        view = service.view(player)
        payload = {"ok": bool(result.get("ok")), "view": view}
        if result.get("error"):
            payload["error"] = result["error"]
        if "seated" in result:
            payload["seated"] = result["seated"]
        if "waiting" in result:
            payload["waiting"] = result["waiting"]
        return self._json(200, payload)

    def _poker_get(self, tail: str) -> None:
        """The poker POC from `projects/poker/`, under the normal login session.

        The difference from `_pages_get` is the point: this route sends no
        sandboxed `Content-Security-Policy`, so the document keeps its real
        origin and its `styles.css` / `js/*.js` sub-resources are same-origin
        requests that carry the session cookie. The tail is unescaped once
        (same rule as `/pages`: a double unescape would turn an encoded
        `%252e%252e` back into `..`) and must resolve inside `projects/poker/`;
        resolution follows symlinks, so a link out of the tree fails the
        containment check too. A directory reached without a trailing slash is
        redirected to the slashed form, because the page's relative asset URLs
        resolve one level up without it.
        """
        if tail in ("", "/"):
            target = POKER_ROOT.resolve()
        else:
            relative = unquote(tail.lstrip("/"))
            if (not relative or relative.startswith("/")
                    or ".." in Path(relative).parts):
                return self._json(404, {"error": "not_found", "path": "/poker"})
            target = (POKER_ROOT / relative).resolve()
            if target != POKER_ROOT and not target.is_relative_to(POKER_ROOT):
                return self._json(404, {"error": "not_found", "path": "/poker"})
        if target.is_dir():
            if not tail.endswith("/"):
                self.send_response(302)
                self.send_header("Location", "/poker" + tail + "/")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            target = target / "index.html"
        if not target.is_file():
            return self._json(404, {"error": "not_found", "path": "/poker"})
        try:
            body = target.read_bytes()
        except OSError:
            return self._json(404, {"error": "not_found", "path": "/poker"})
        mime = PAGES_MIME.get(target.suffix.lower(),
                              "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _gmail_disconnect(self) -> None:
        who = self._identity() or {}
        manager = getattr(self.server, "email_manager", None)
        accounts = getattr(self.server, "gmail_accounts", None)
        if manager is None or accounts is None:
            return self._json(404, {"error": "gmail_not_configured"})
        manager.stop_user(str(who.get("id") or ""))
        try:
            removed = accounts.disconnect(str(who.get("id") or ""))
        except ValueError:
            return self._json(400, {"error": "bad_user"})
        return self._json(200, {"ok": True, "disconnected": bool(removed)})

    def _google_failed(self, message: str, extra: str = "",
                       cookies: tuple[str, ...] = ()) -> None:
        """A dead end that explains itself and offers the way back.

        A one-off page rather than JSON: this happens in a browser mid-redirect,
        where a JSON body is not something anyone can act on. `extra` is
        trusted HTML appended below the message; `cookies` are sent with the
        response before the page is shown.
        """
        body = (
            "<!doctype html><meta charset=\"utf-8\">"
            f"<title>sign-in failed · {html.escape(APP_NAME)}</title>"
            "<body style=\"font:15px/1.5 system-ui,sans-serif;padding:2rem\">"
            f"<p>Google sign-in failed: {html.escape(message)}</p>"
            f"{extra}"
            '<p><a href="/login">try again</a></p>'
        ).encode("utf-8")
        self.send_response(400)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; style-src 'unsafe-inline'; "
                         "base-uri 'none'")
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def _result(self, result: dict, ok_code: int = 202) -> None:
        if result.get("ok"):
            self._json(ok_code, result)
        elif result.get("reason") in {"busy", "held"}:
            self._json(409, result)
        elif result.get("reason") == "shutting_down":
            self._json(503, result)
        else:
            self._json(400, result)

    def _lease_lost(self) -> None:
        self._json(401, {
            "error": "lease_lost",
            "message": "another client controls this session",
        })

    def _host_allowed(self) -> bool:
        """The DNS-rebinding guard: answer only to names we issued.

        A foreign page can make a victim's browser send requests to
        `http://192.168.x.x:8765`, and with no token that would be enough to
        drive the agent. It cannot, however, make the browser send a `Host`
        header other than its own origin — so a rebinding attack shows up as an
        unexpected `Host` and is refused here, before any route runs.
        """
        allowed = getattr(self.server, "allowed_hosts", None)
        if not allowed:
            return True
        host = (self.headers.get("Host") or "").strip().lower()
        if host in allowed:
            return True
        # Behind a TLS proxy the `Host` usually arrives without the port this
        # server bound — 443 is implied, and the proxy preserves the name — so
        # compare the names too. The name is the part the guard is about: a
        # rebinding attack can only ever present a name of its own.
        name = _PORT_SUFFIX.sub("", host)
        return any(name == _PORT_SUFFIX.sub("", entry) for entry in allowed)

    def _login_page(self) -> None:
        """The picker: one form per user, posting to `/login`.

        Rendered here rather than fetched, because a page that needs an API
        call to list its own buttons would have to be public anyway. The rows
        are escaped, and the user id is the only value carried in the form.
        """
        if self._identity() is not None:
            return self._redirect("/")
        try:
            page = _ui_text("login.html")
        except OSError:
            return self._json(500, {"error": "login_page_missing",
                                    "path": str(LOGIN_PAGE)})
        rows = []
        google = self.server.google  # type: ignore[attr-defined]
        # A server with Google has no picker at all, whatever a row's provider
        # says: listing one would be a button that signs in with no password,
        # which is the thing Google is here to replace. `_login` refuses the
        # form for the same reason.
        visible = [] if google is not None else self.server.users.all()  # type: ignore[attr-defined]
        for user in visible:
            user_id = html.escape(str(user.get("id") or ""), quote=True)
            name = html.escape(str(user.get("name") or user_id))
            detail = html.escape(str(user.get("email") or
                                     f"{user.get('provider') or 'demo'} account"))
            initial = html.escape((str(user.get("name") or "?").strip() or "?")[0].upper())
            rows.append(
                '<form method="post" action="/login">'
                f'<input type="hidden" name="user" value="{user_id}">'
                '<button class="user" type="submit">'
                f'<span class="avatar">{initial}</span>'
                f'<span class="who"><strong>{name}</strong>'
                f'<span class="sub-line">{detail}</span></span>'
                '</button></form>'
            )
        # Google is a door into an account that already exists here, never a
        # way to make one. The page therefore shows nothing about the guest
        # list: who is on it, whether it is empty, or how to join it is not
        # information a visitor needs.
        if google is not None:
            block = ('<a class="google" href="/login/google">'
                     'Continue with Google</a>')
            note = ""
            empty = ""
        else:
            block = ""
            note = ("Demo sign-in: no password. Put the console's "
                    "google.client_id and google.client_secret in "
                    "config/server.json to sign in with Google instead.")
            empty = ('<p class="empty">No users yet — add one to '
                     'config/users.json.</p>')
        body = page.replace("{{GOOGLE}}", block).replace(
            "{{USERS}}", "".join(rows) or empty,
        ).replace("{{NOTE}}", note).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
            "form-action 'self'; base-uri 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _legal_page(self) -> None:
        """The public terms and privacy notice, read from disk per request."""
        try:
            page = _ui_text("legal.html")
        except OSError:
            return self._json(500, {"error": "legal_page_missing",
                                    "path": str(LEGAL_PAGE)})
        body = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; "
            "base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _index(self) -> None:
        """The page itself, read from disk per request so editing it needs no restart."""
        try:
            body = _ui_text("index.html").encode("utf-8")
        except OSError:
            return self._json(500, {"error": "web_ui_missing", "path": str(WEB_INDEX)})
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page renders model and tool output, and that output can contain
        # anything. No remote script, no inline event handlers, and no
        # navigation: a fetch to somewhere else is the only way out.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data: blob:; base-uri 'none'; "
            "form-action 'none'; manifest-src 'self'",
            # `data:` and `blob:` are for the composer's own thumbnails; the
            # transcript's images come from /image/<id> and are 'self'.
            # `manifest-src` is spelled out because it does not fall back to
            # `script-src`: with `default-src 'none'` the browser would block
            # the manifest, and Chrome does not offer an install without it.
            # Service-worker registration needs no rule of its own — CSP falls
            # back through `child-src` to `script-src`, which is already 'self'.
        )
        self.end_headers()
        self.wfile.write(body)

    # -- GET ---------------------------------------------------------------- #

    def do_GET(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})
        url = urlsplit(self.path)
        if url.path == "/login":
            return self._login_page()
        if url.path == "/login/google":
            # Public, and before the identity check: this is how a browser
            # gets an identity. The `Host` guard above still ran.
            return self._google(url)
        if url.path in {"/terms", "/privacy"}:
            # Public, like /login: the terms and privacy notice must be
            # readable before anyone signs in. The `Host` guard above still ran.
            return self._legal_page()
        if url.path == "/poker/login":
            # Public landing for poker-only players: no agent account needed.
            return self._poker_login_page()
        if url.path == "/poker/login/google":
            # Public: this is how a poker-only player gets an identity.
            return self._poker_google(url)
        if url.path == "/poker" or url.path.startswith("/poker/"):
            if not self._poker_enabled():
                return self._json(404, {"error": "not_found",
                                        "path": url.path})
            if url.path.startswith("/poker/api/"):
                return self._poker_api_get(url)
            if self._poker_identity() is None:
                return self._redirect("/poker/login")
            return self._poker_get(url.path[len("/poker"):])
        if url.path in WEB_ASSETS:
            # The shell and its assets name no user and carry no data, so they
            # stay public: an installed app can still load its shell before
            # anyone has signed in.
            return self._asset(url.path)
        if self._identity() is None:
            if url.path in {"/", "/index.html"}:
                return self._redirect("/login")
            return self._login_required()
        if url.path in {"/", "/index.html"}:
            return self._index()
        if url.path.startswith("/api/todo/"):
            return self._todo_call("GET", url)
        if url.path == "/gmail/google":
            # Signed-in only: each user connects their own mailbox here.
            return self._gmail(url)
        if url.path == "/gmail/status":
            return self._gmail_status()
        if url.path.startswith("/gmail/attachment/"):
            return self._gmail_attachment(url.path[len("/gmail/attachment/"):])
        if url.path == "/pages" or url.path.startswith(PAGES_PREFIX):
            return self._pages_get(url.path[len("/pages"):])
        if url.path == "/me":
            who = self._identity() or {}
            return self._json(200, {"user": {key: who.get(key) for key in
                                              ("id", "name", "email", "kind")}})
        if url.path == "/capabilities":
            # The page's format list and limits come from here, so it never
            # keeps a second copy of what the server can read.
            return self._json(200, capabilities())
        if url.path == "/transcript":
            return self._json(200, self.session.transcript())
        if url.path == "/chats":
            return self._chat_list()
        if url.path == "/history":
            return self._history(url.query)
        if url.path == "/status":
            return self._json(200, self.session.status())
        if url.path == "/reasoning":
            return self._json(200, {"ok": True,
                                    "reasoning_effort": self.session.reasoning_effort})
        if url.path == "/push/vapid-public-key":
            # The page subscribes with this user's key, so it is never baked
            # into a cached shell; regenerating it invalidates old
            # subscriptions, which the 404/410 prune cleans up.
            who = self._identity() or {}
            key = self.server.push_sender.public_key(who["id"])  # type: ignore[attr-defined]
            if not key:
                return self._json(503, {"error": "push_unavailable",
                                        "message": "no VAPID public key"})
            return self._json(200, {"public_key": key})
        if url.path == "/events":
            return self._events(url.query)
        if url.path.startswith("/image/"):
            return self._image(url.path[len("/image/"):])
        if url.path.startswith("/file/"):
            return self._file(url.path[len("/file/"):])
        if url.path.startswith("/view/"):
            return self._view(url.path[len("/view/"):])
        if url.path.startswith(DOC_PREFIX):
            # `?raw=1` asks for the file's bytes instead of the viewer page;
            # the query never reaches the resolved path.
            return self._doc_get(url.path[len(DOC_PREFIX):], url.query)
        self._json(404, {"error": "not_found", "path": url.path})

    def _asset(self, route: str) -> None:
        """One static file from the allowlist above."""
        name, mime = WEB_ASSETS[route]
        try:
            body = (WEB_DIR / name).read_bytes()
        except OSError:
            return self._json(404, {"error": "asset_missing", "path": name})
        # The manifest names the installed app, so it is templated too.
        if route == "/manifest.webmanifest":
            body = body.replace(APP_NAME_TOKEN.encode(), APP_NAME.encode())
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _image(self, image_id: str) -> None:
        """One stored image, addressed by the id a transcript holds."""
        entry = self.uploads.lookup(image_id)
        if entry is None:
            return self._json(404, {"error": "not_found", "path": "/image"})
        self._stored(entry, "/image")

    def _file(self, doc_id: str) -> None:
        """The document itself, so an attachment stays openable from the log.

        The bytes reach the store only if a registered format claimed them,
        and the type is sent exactly and with `nosniff`, so a crafted file
        cannot come back as something the browser will execute.
        """
        entry = self.uploads.file(doc_id)
        if entry is None:
            return self._json(404, {"error": "not_found", "path": "/file"})
        self._stored(entry, "/file")

    def _view(self, doc_id: str) -> None:
        """The document viewer: one page that opens one stored file.

        Behind the same identity check as every other chat route — this
        dispatcher's `do_GET` has already refused an anonymous request before
        any of these branches run, exactly as it does for `/file/<id>`.
        """
        entry = self.uploads.file(doc_id)
        if entry is None:
            return self._json(404, {"error": "not_found", "path": "/view"})
        path, _mime = entry
        name = self.uploads.name(doc_id) or path.name
        try:
            page = _ui_text("view.html")
        except OSError:
            return self._json(500, {"error": "web_ui_missing",
                                    "path": str(VIEW_PAGE)})
        body = (page.replace(APP_NAME_TOKEN, APP_NAME)
                    .replace("{{DOC_ID}}", html.escape(doc_id, quote=True))
                    .replace("{{DOC_PATH}}", "")
                    .replace("{{DOC_RAW_URL}}", "")
                    .replace("{{FILENAME}}", html.escape(name, quote=True))
                    .replace("{{EDITABLE}}", "false")
                    .encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # The page fetches /file/<id> and nothing else, and renders the
        # document through markdown.js (textContent, never markup) or an
        # iframe of the same origin.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self'; frame-src 'self'; "
            "base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    # -- /doc: path-based files under projects/ and documents/ -------------- #

    def _doc_target(self, relative: str) -> tuple[Path | None, Path | None]:
        """`(resolved_path, error_json)` for a `/doc` request.

        `error_json` is a `(status, payload)` pair to send as-is, or `None`
        when the request is in scope: anonymous first (login_required, like
        every other route), then traversal/escape (404 — a path that does not
        resolve inside the repo root is reported as missing, not as a hint),
        then out-of-scope for this identity (403).
        """
        who = self._identity()
        if who is None:
            return None, (401, {"error": "login_required", "login": "/login"})
        root = getattr(self.server, "userdata", None)
        users_root = root.root if root else USERS_DATA_ROOT
        decoded = unquote(relative)
        if decoded.startswith("u/") or decoded.startswith("g/"):
            resolved = _resolve_alias_doc(decoded, str(who.get("id") or ""),
                                          users_root)
        else:
            resolved = _resolve_doc_path(relative)
        if resolved is None:
            return None, (404, {"error": "not_found", "path": "/doc"})
        scopes = _doc_scope(who, users_root,
                            getattr(self.server, "knowledge_groups", ())) or []
        roots = []
        for root in scopes:
            try:
                roots.append(root.resolve())
            except OSError:  # pragma: no cover - the repo root always exists
                continue
        if any(resolved.is_relative_to(root) for root in roots):
            return resolved, None
        return None, (403, {"error": "out_of_scope"})

    def _doc_get(self, relative: str, query: str = "") -> None:
        """Read one file under an allowed root.

        Markdown/text (strict UTF-8, no NUL, at most `MAX_TEXT_BYTES` — the
        same rules the text format uses to claim an upload) is rendered
        through the viewer page. PDFs embed in an iframe. Anything else gets
        a minimal download response, behind the same auth and scope.

        With `?raw=1` the bytes themselves are sent instead of the viewer
        page — same auth and scope — so the page can fetch its source and
        PUT it back without the HTML getting in the way.
        """
        resolved, error = self._doc_target(relative)
        if error is not None:
            return self._json(error[0], error[1])
        assert resolved is not None
        try:
            data = resolved.read_bytes()
        except OSError:
            return self._json(404, {"error": "not_found", "path": "/doc"})
        params = parse_qs(query)
        # `?meta=1`: what the chat's overlay needs to draw this file — its
        # name and whether this identity may write it — without the page
        # HTML. Scope and existence were already checked above.
        if params.get("meta", [""])[0] == "1":
            who = self._identity() or {}
            root = getattr(self.server, "userdata", None)
            self._json(200, {
                "name": resolved.name,
                "editable": bool(_doc_scope(
                    who, root.root if root else USERS_DATA_ROOT,
                    getattr(self.server, "knowledge_groups", ()))),
            })
            return
        raw = params.get("raw", [""])[0] == "1"
        if raw:
            mime = {".md": "text/markdown", ".txt": "text/plain",
                    ".pdf": "application/pdf"}.get(resolved.suffix.lower())
            if mime is None:
                # Non-text keeps the same 415 as the page route.
                self._json(415, {"error": "unsupported_type",
                                 "message": "non-text files are not served here"})
                return
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if resolved.suffix.lower() == ".pdf":
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if self._doc_is_text(data):
            return self._doc_page(resolved)
        # Non-text: refused rather than served. The viewer only renders text
        # and PDFs, and a download route would duplicate `/file/<id>` with a
        # second scope check to keep honest.
        self._json(415, {"error": "unsupported_type",
                         "message": "non-text files are not served here"})

    @staticmethod
    def _doc_is_text(data: bytes) -> bool:
        """The text format's rules: strict UTF-8, no NUL, within the cap."""
        if not data or b"\x00" in data:
            return False
        try:
            data.decode("utf-8", "strict")
        except UnicodeDecodeError:
            return False
        return len(data) <= MAX_TEXT_BYTES

    def _doc_page(self, resolved: Path) -> None:
        """The viewer page for a path, with the path and editability baked in.

        Editability mirrors the write scope exactly, so the button only shows
        where a PUT would actually succeed.
        """
        who = self._identity() or {}
        root = getattr(self.server, "userdata", None)
        editable = bool(_doc_scope(who, root.root if root else USERS_DATA_ROOT,
                                   getattr(self.server, "knowledge_groups", ())))
        relative = unquote(self.path[len(DOC_PREFIX):])
        try:
            page = _ui_text("view.html")
        except OSError:
            return self._json(500, {"error": "web_ui_missing",
                                    "path": str(VIEW_PAGE)})
        # The page fetches its bytes (and PUTs them back) at this same path
        # with `?raw=1`; the tail is encoded exactly the way view.js builds it.
        raw_url = (DOC_PREFIX + quote(relative) + "?raw=1")
        body = (page.replace(APP_NAME_TOKEN, APP_NAME)
                    .replace("{{DOC_ID}}", "")
                    .replace("{{DOC_PATH}}", html.escape(relative, quote=True))
                    .replace("{{DOC_RAW_URL}}", html.escape(raw_url, quote=True))
                    .replace("{{FILENAME}}", html.escape(resolved.name,
                                                         quote=True))
                    .replace("{{EDITABLE}}",
                             "true" if editable else "false")
                    .encode("utf-8"))
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        # Same policy as the id-based viewer: the page runs markdown.js from
        # 'self' and builds DOM with textContent only.
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self'; frame-src 'self'; "
            "base-uri 'none'; form-action 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _doc_put(self, relative: str) -> None:
        """Overwrite one text file, atomically, within the same scope.

        The body is raw `text/plain`, capped at `MAX_TEXT_BYTES`, must decode
        as strict UTF-8 with no NUL byte, and the target must be `.md` or
        `.txt`. The write goes to a temp file in the target directory and is
        renamed over the original, so a reader never sees a half-written file.
        """
        resolved, error = self._doc_target(relative)
        if error is not None:
            return self._json(error[0], error[1])
        assert resolved is not None
        if resolved.suffix.lower() not in DOC_WRITE_EXTS:
            return self._json(400, {"error": "bad_extension",
                                    "message": "only .md and .txt are writable"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            return self._json(400, {"error": "bad_request"})
        if length > MAX_TEXT_BYTES:
            return self._json(413, {"error": "too_large",
                                    "message": f"body over {MAX_TEXT_BYTES} bytes"})
        data = self.rfile.read(length) if length else b""
        if b"\x00" in data:
            return self._json(400, {"error": "bad_content",
                                    "message": "NUL byte: not text"})
        try:
            data.decode("utf-8", "strict")
        except UnicodeDecodeError:
            return self._json(400, {"error": "bad_content",
                                    "message": "not valid UTF-8"})
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            temp = resolved.with_name(resolved.name + ".tmp-write")
            temp.write_bytes(data)
            os.replace(temp, resolved)
        except OSError as exc:
            return self._json(500, {"error": "write_failed",
                                    "message": str(exc)})
        self._json(200, {"ok": True})

    def _stored(self, entry: tuple[Path, str], route: str) -> None:
        """Send one stored file's bytes, or the 404 its route reports."""
        path, mime = entry
        try:
            body = path.read_bytes()
        except OSError:
            return self._json(404, {"error": "not_found", "path": route})
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        # An id names these bytes for good: a stored file is never rewritten,
        # so a window may keep it instead of refetching on every resync.
        self.send_header("Cache-Control", "private, max-age=31536000, immutable")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Disposition", f'inline; filename="{path.name}"')
        self.end_headers()
        self.wfile.write(body)

    def _chat_list(self) -> None:
        """This user's chats, most recently used first.

        Reading the list is also how a user gets their first chat: the index
        adopts an old transcript, or starts a new chat, when the list is empty.
        """
        who = self._identity() or {}
        entries = self.server.chats_index.list(who["id"])  # type: ignore[attr-defined]
        self._json(200, {"chats": entries, "active": entries[0]["id"]})

    def _history(self, query: str) -> None:
        """Whole archived segments, newest first, for the page's scroll-back.

        Display only: these messages never re-enter the prompt. `before` is the
        oldest sequence number the page already holds, so the cursor is the
        number itself; omitting it starts at the newest segment.
        """
        params = parse_qs(query)
        try:
            before: int | None = int(params["before"][0])
        except (KeyError, IndexError, ValueError):
            before = None
        try:
            limit = int(params.get("limit", ["3"])[0])
        except (IndexError, ValueError):
            limit = 3
        limit = max(1, min(limit, MAX_HISTORY_SEGMENTS))
        archive = self.session.archive
        if archive is None:
            return self._json(200, {"segments": [], "more": False})
        try:
            segments = archive.history(before=before, limit=limit)
        except OSError as exc:
            return self._json(500, {"error": "archive_unreadable",
                                    "message": str(exc)})
        oldest = segments[-1]["seq"] if segments else None
        more = bool(oldest is not None and archive.has_before(oldest))
        self._json(200, {"segments": segments, "more": more})

    def _events(self, query: str) -> None:
        try:
            since = int(parse_qs(query).get("since", ["0"])[0])
        except ValueError:
            since = 0
        # Keep the `since` beside the subscriber so a gap sent down this
        # stream can be logged with the point the client was trying to follow.
        since_at_subscribe = since
        sub = self.session.subscribe(since)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        # `no-transform` plus nginx's `X-Accel-Buffering` opt this response out
        # of proxy buffering: with buffering on, nginx holds every delta until
        # its buffer fills, so the page shows nothing — not even the typing
        # dots — and then the whole answer lands at once.
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not sub.closed:
                records, gap = sub.next_batch(HEARTBEAT)
                if gap is not None:
                    record = {"seq": gap, "event": "gap"}
                    log(f"events: gap sent to subscriber (resume at "
                        f"seq {gap}, subscribed since {since_at_subscribe})")
                    self.wfile.write(
                        f"event: gap\ndata: {json.dumps(record)}\n\n".encode("utf-8")
                    )
                for record in records:
                    self.wfile.write(
                        f"event: {record['event']}\ndata: {json.dumps(record)}\n\n"
                        .encode("utf-8")
                    )
                if not records and gap is None:
                    self.wfile.write(b": hb\n\n")  # also detects a dead peer
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.session.unsubscribe(sub)
            self.close_connection = True

    # -- POST --------------------------------------------------------------- #

    def do_PUT(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})
        url = urlsplit(self.path)
        if url.path.startswith(DOC_PREFIX):
            return self._doc_put(url.path[len(DOC_PREFIX):])
        self._json(404, {"error": "not_found", "path": url.path})

    def do_PATCH(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})
        url = urlsplit(self.path)
        if self._identity() is None:
            return self._login_required()
        if not url.path.startswith("/api/todo/"):
            return self._json(404, {"error": "not_found", "path": url.path})
        try:
            body = self._body()
        except _TooLarge as exc:
            return self._json(413, {"error": "too_large", "message": str(exc)})
        if body is None:
            return self._json(400, {"error": "bad_json"})
        return self._todo_call("PATCH", url, body=body)

    def do_DELETE(self) -> None:  # noqa: N802 - http.server naming
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})
        url = urlsplit(self.path)
        if self._identity() is None:
            return self._login_required()
        if not url.path.startswith("/api/todo/"):
            return self._json(404, {"error": "not_found", "path": url.path})
        return self._todo_call("DELETE", url)

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})

        url = urlsplit(self.path)
        route = url.path

        if route == "/login":
            return self._login()
        if route == "/logout":
            return self._logout()
        if route.startswith("/poker/api/"):
            # Poker players use the poker cookie (or a normal login), not the
            # agent login gate, so the API is dispatched before it.
            return self._poker_api_post(route)

        if self._identity() is None:
            return self._login_required()

        try:
            body = self._body(UPLOAD_LIMIT if route == "/upload" else BODY_LIMIT)
        except _TooLarge as exc:
            return self._json(413, {"error": "too_large", "message": str(exc)})
        if body is None:
            return self._json(400, {"error": "bad_json"})

        if route.startswith("/api/todo/"):
            return self._todo_call("POST", url, body=body)

        if route == "/gmail/disconnect":
            return self._gmail_disconnect()

        if route == "/chats":
            # A new chat starts empty and is named by a random phrase; the
            # page switches to it. The agent behind it is built on first use,
            # so making one is a line in the index, not a session.
            who = self._identity() or {}
            entry = self.server.chats_index.create(who["id"])  # type: ignore[attr-defined]
            return self._json(201, {"ok": True, "chat": entry})

        if route == "/chats/title":
            # Sent on every keystroke while a title is being edited, so the
            # answer stays small and the write is a whole-file rewrite of a
            # short list.
            title = body.get("title")
            if not isinstance(title, str):
                return self._json(400, {"error": "bad_title",
                                        "message": "title must be a string"})
            entry = self.server.chats_index.rename(  # type: ignore[attr-defined]
                (self._identity() or {})["id"],
                str(body.get("chat") or ""),
                title[:MAX_TITLE],
            )
            if entry is None:
                return self._json(404, {"error": "unknown_chat"})
            return self._json(200, {"ok": True, "chat": entry})

        if route == "/chats/delete":
            # The chat leaves the list; its transcript, uploads and archive
            # stay on disk. A turn in progress is protected the same way a
            # take-over is: it finishes, then the chat can go.
            who = self._identity() or {}
            chat_id = str(body.get("chat") or "")
            if self.server.chats_index.get(who["id"], chat_id) is None:  # type: ignore[attr-defined]
                return self._json(404, {"error": "unknown_chat"})
            # The main chat is persistent: it stays in the list, and only the
            # side chats can be deleted.
            if self.server.chats_index.is_main(who["id"], chat_id):  # type: ignore[attr-defined]
                return self._json(403, {"error": "main_chat",
                                        "message": "the main chat cannot be deleted"})
            existing = self.server.chats.peek(chat_id)  # type: ignore[attr-defined]
            if existing is not None and existing.session.busy:
                return self._json(409, {"ok": False, "reason": "busy",
                                        "message": "turn in progress, please wait"})
            self.server.chats_index.remove(who["id"], chat_id)  # type: ignore[attr-defined]
            self.server.chats.drop(chat_id)  # type: ignore[attr-defined]
            return self._json(200, {"ok": True, "chat": chat_id})

        if route == "/upload":
            # Not tied to a lease: an upload is inert until a turn names it, so
            # a refused turn leaves nothing to clean up and nothing to undo.
            data = body.get("data")
            if not isinstance(data, str) or not data:
                return self._json(400, {"error": "bad_upload",
                                        "message": "expected a base64 data URL"})
            name = body.get("name")
            try:
                # The store sniffs the bytes: an image is stored as is, a PDF
                # or Office file is classified page by page on the way in, so
                # the page can label it and the turn knows what it costs.
                attachment = self.uploads.save_data_url(
                    data, name if isinstance(name, str) else None
                )
            except AttachmentError as exc:
                return self._json(400, {"error": "bad_upload", "message": str(exc)})
            return self._json(201, {"ok": True, "attachment": attachment})

        if route in {"/attach", "/takeover"}:
            client = str(body.get("client") or "unknown")[:120]
            host = str(body.get("host") or "unknown")[:120]
            method = self.session.attach if route == "/attach" else self.session.takeover
            return self._result(method(client, host), ok_code=200)

        lease = body.get("lease")

        if route == "/detach":
            if not self.session.verify(lease):
                return self._lease_lost()
            self.session.release(lease)
            return self._no_content()

        if route == "/ping":
            if not self.session.verify(lease):
                return self._lease_lost()
            return self._json(200, {"ok": True, "busy": self.session.busy})

        if route == "/push/subscribe":
            # Body is the browser's PushSubscription JSON. Only https
            # endpoints are kept: those are the only ones a browser can
            # produce, and anything else is not worth storing.
            who = self._identity() or {}
            sub = body.get("subscription")
            if not isinstance(sub, dict):
                sub = body
            if not self.server.pushes.add(who["id"], sub):  # type: ignore[attr-defined]
                return self._json(400, {"error": "bad_subscription",
                                        "message": "expected a PushSubscription "
                                                   "with an https endpoint and keys"})
            return self._json(201, {"ok": True})

        if route == "/push/unsubscribe":
            who = self._identity() or {}
            endpoint = str(body.get("endpoint") or "")
            removed = self.server.pushes.remove(who["id"], endpoint)  # type: ignore[attr-defined]
            return self._json(200, {"ok": True, "removed": removed})

        if route == "/turn":
            # A cookie carries no lease: the turn itself is the lock
            # (`start_turn` refuses while one is running), so a browser tab
            # that reloads must not have to take anything over. The operator's
            # bearer clients still prove ownership on every turn.
            if self._operator() and not self.session.verify(lease):
                return self._lease_lost()
            raw = body.get("images") or []
            if not isinstance(raw, list):
                return self._json(400, {"error": "bad_images",
                                        "message": "images must be a list of ids"})
            if len(raw) > MAX_TURN_IMAGES:
                return self._json(400, {
                    "error": "bad_images",
                    "message": f"at most {MAX_TURN_IMAGES} images per message",
                })
            images = []
            for value in raw:
                if not isinstance(value, str) or not self.uploads.lookup(value):
                    return self._json(400, {"error": "bad_image",
                                            "message": f"unknown image: {value!r}"})
                images.append(value)
            raw_files = body.get("files") or []
            if not isinstance(raw_files, list):
                return self._json(400, {"error": "bad_files",
                                        "message": "files must be a list of {id, mode}"})
            if len(raw_files) > MAX_TURN_FILES:
                return self._json(400, {
                    "error": "bad_files",
                    "message": f"at most {MAX_TURN_FILES} documents per message",
                })
            files = []
            for entry in raw_files:
                # A bare id means "classify it the way the server did".
                if not isinstance(entry, dict):
                    entry = {"id": entry}
                mode = str(entry.get("mode") or "auto")
                if mode not in DOC_MODES:
                    return self._json(400, {
                        "error": "bad_files",
                        "message": "mode must be auto, text or image",
                    })
                part = self.uploads.describe(str(entry.get("id") or ""), mode)
                if part is None:
                    return self._json(400, {"error": "bad_file",
                                            "message": "unknown document: "
                                                       f"{entry.get('id')!r}"})
                files.append(part)
            return self._result(self.session.start_turn(
                str(body.get("text") or ""), images, files
            ))

        if route == "/stop":
            # Ending a turn is not running one, so this takes no lease: any
            # window showing the conversation may end its answer. Always 202,
            # because the click and the turn's own ending race by design.
            if self._operator() and not self.session.verify(lease):
                return self._lease_lost()
            return self._result(self.session.stop_turn(), ok_code=202)

        if route == "/reasoning":
            # Not a turn: it decides how the *next* turn asks the model, so it
            # needs no lease and is allowed while another window's turn runs.
            return self._result(
                self.session.set_reasoning_effort(body.get("effort")), ok_code=200
            )

        if route == "/reset":
            if self._operator() and not self.session.verify(lease):
                return self._lease_lost()
            result = self.session.reset()
            if result.get("ok"):
                # No transcript references the files now, so this is the moment
                # to hand the disk back instead of leaking it.
                self.uploads.purge()
            return self._result(result)

        if route == "/shutdown":
            # Token-only on purpose: operator commands must not depend on a
            # lease that may be orphaned by a client that went to sleep, and
            # must not be reachable from the no-auth page.
            if not self._bearer():
                return self._json(401, {"error": "unauthorized",
                                        "message": "shutdown needs the bearer token"})
            now = parse_qs(url.query).get("now", ["0"])[0] not in {"", "0", "false"}
            self.server.chats.begin_shutdown()  # type: ignore[attr-defined]
            self._json(202, {
                "mode": "now" if now else "graceful",
                "turn_active": self.server.chats.busy(),  # type: ignore[attr-defined]
            })
            self.wfile.flush()
            threading.Thread(
                target=self.server.stop, args=(now,), name="stop", daemon=True
            ).start()
            return

        if route == "/restart":
            # Restart in place: re-exec this process so code changes on disk
            # take effect without a manual `agentctl restart`. Cookie sessions
            # and the transcript survive (both are on disk); only the running
            # process is replaced. Refused while a turn is running unless
            # `now` is set, for the same reason /shutdown is: a half turn is
            # not resumable.
            if self.server.chats.busy():  # type: ignore[attr-defined]
                now = parse_qs(url.query).get("now", ["0"])[0] not in {"", "0", "false"}
                if not now:
                    return self._json(409, {
                        "error": "busy",
                        "message": "a turn is running; retry with ?now=1 to restart anyway"})
            # Acknowledge before the process replaces itself, the same way
            # /shutdown flushes its 202 before the stop thread runs. Without
            # this the browser's fetch gets no response at all — the connection
            # just drops mid-restart and the proxy reports a 502.
            self._json(202, {"mode": "restarting",
                             "message": "restarting in place; the page will reconnect"})
            self.wfile.flush()
            self.server.reload()
            return

        self._json(404, {"error": "not_found", "path": route})


def make_server(
    chats: ChatRegistry,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    verbose: bool = False,
    users: UserStore | None = None,
    logins: LoginStore | None = None,
    pushes: PushStore | None = None,
    push_sender: PushSender | None = None,
    google: oauth.Client | None = None,
    secure_cookies: bool | None = None,
    chats_index: ChatIndex | None = None,
    gmail_client: oauth.Client | None = None,
    gmail_accounts: GmailAccounts | None = None,
    userdata: UserData | None = None,
    knowledge_groups: Iterable[GroupSettings] = (),
    pages_enabled: bool = True,
    poker: PokerService | None = None,
    todo_api: TodoApi | None = None,
    todo_enabled: bool = True,
    welcome_delay: float = 0.5,
) -> _Server:
    httpd = _Server((host, port), Handler)
    httpd.chats = chats
    data = userdata or UserData(USERS_DATA_ROOT)
    httpd.userdata = data
    httpd.knowledge_groups = tuple(knowledge_groups or ())
    # Which chats each user has, and what they are called. Created here too so
    # a caller that only wants a server (a test, `make_server` directly) still
    # gets one, with the same transcript probe the real server uses.
    httpd.chats_index = chats_index or ChatIndex(
        data.root, legacy=data.has_legacy_transcript,
    )
    httpd.users = users or UserStore(USERS_PATH)
    httpd.logins = logins or LoginStore(RUNTIME_DIR / "sessions.json")
    httpd.pushes = pushes or PushStore(data.root)
    httpd.push_sender = push_sender or PushSender(httpd.pushes)
    httpd.token = token or secrets.token_urlsafe(32)
    httpd.verbose = verbose
    httpd.google = google
    httpd.gmail_client = gmail_client
    httpd.gmail_accounts = gmail_accounts
    httpd.pages_enabled = pages_enabled
    poker_root = data.root / "poker"
    httpd.poker = poker or PokerService(
        PokerSettings(), poker_root / "poker_player.json",
        poker_root / "poker_sessions.json")
    httpd.todo_api = todo_api
    httpd.todo_enabled = todo_enabled
    httpd.gmail_flows = {}
    httpd.gmail_flows_lock = threading.Lock()
    httpd.email_manager = None
    origin = (google.origin if google is not None else
              gmail_client.origin if gmail_client is not None else "")
    httpd.onboarding = Onboarding(data, httpd.chats_index, chats, origin=origin,
                                  delay=welcome_delay)
    # Behind a proxy the scheme is not visible from inside the process, so the
    # redirect URI is the witness: HTTPS there means HTTPS in the browser.
    httpd.secure_cookies = (bool(google and google.secure)
                            if secure_cookies is None else secure_cookies)
    return httpd


_PORT_SUFFIX = re.compile(r":\d+$")

# A stored upload: a 16-hex id and a format suffix. Used only by the one-time
# move of pre-account uploads into the operator's directory.
_UPLOAD_FILE = re.compile(r"^[0-9a-f]{16}\.[a-z0-9]+$")


def _host_entry(name: str, port: int) -> str:
    """`host:port`, bracketing IPv6 literals, and leaving an explicit port alone.

    `::1` looks like it already has a port (`:1`), so an unbracketed name with
    more than one colon is a literal, not `host:port`.
    """
    name = name.strip().lower()
    if name.startswith("[") and name.endswith("]"):
        return f"{name}:{port}"
    if name.count(":") == 1 and _PORT_SUFFIX.search(name):
        return name
    return f"[{name}]:{port}" if ":" in name else f"{name}:{port}"


# Addresses that mean "every interface" rather than one you can type.
_WILDCARD_HOSTS = {"", "0.0.0.0", "::", "[::]"}


def _local_names() -> list[str]:
    """The names this machine is reachable by from here: hostname, FQDN, and
    the addresses on its interfaces.

    Only consulted when the server binds a wildcard, because then it really is
    both at `localhost` and at its LAN address, and the `Host` guard has to
    accept either. The addresses are local literals, never remote names, so
    this widens nothing a rebinding page could use: it can only present a name
    of its own, which is still not in the set.
    """
    names = {socket.gethostname(), socket.getfqdn()}
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None,
                                   proto=socket.IPPROTO_TCP)
    except OSError:
        infos = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]  # drop an IPv6 scope id
        if address:
            names.add(address)
    # A hostname often resolves to nothing useful (or only 127.0.1.1); the
    # address a client actually reaches is the one the routing table picks.
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("192.0.2.1", 9))  # TEST-NET-1: sets a route, sends nothing
        names.add(probe.getsockname()[0])
    except OSError:
        pass
    finally:
        probe.close()
    return sorted(names)


def _allowed_hosts(host: str, port: int, extra: list[str]) -> set[str]:
    """Every `Host` this server answers to: what it bound, plus how you reach it."""
    names = [host, "localhost", "127.0.0.1", "::1", socket.gethostname()]
    if str(host).strip().lower() in _WILDCARD_HOSTS:
        names += _local_names()
    return {_host_entry(name, port) for name in names + list(extra) if name}


# --------------------------------------------------------------------------- #
# Process lifecycle
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    # Server defaults come from config/server.json. Reading them before
    # argparse lets the flags and their help text describe this deployment.
    try:
        settings = load_server_config()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(
        prog="python -m miniagent.server",
        description="Run the agent as a server with one long-lived session.",
    )
    parser.add_argument("--host", default=settings.server.host or "127.0.0.1",
                        help="Bind address (default from config/server.json, else "
                             "127.0.0.1; no TLS, so keep it local). Use 0.0.0.0 to "
                             "answer on localhost and the LAN address both")
    parser.add_argument("--port", type=int,
                        default=(settings.server.port if settings.server.port is not None
                                 else 8765),
                        help="0 picks a free port")
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--provider", choices=list(KNOWN_PROVIDERS),
                        default=settings.main_provider or "ollama")
    parser.add_argument("--model",
                        default=os.environ.get("MINIAGENT_MODEL"))
    parser.add_argument("--base-url",
                        default=os.environ.get("MINIAGENT_BASE_URL"))
    parser.add_argument("--api-key",
                        default=os.environ.get("MINIAGENT_API_KEY"))
    parser.add_argument("--max-steps", type=int, default=None,
                        help="Model calls per turn (default from "
                             "config/server.json, else 50)")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--no-stream", action="store_true")
    parser.add_argument("--context-tokens", type=int,
                        default=os.environ.get(
                            "MINIAGENT_CONTEXT_TOKENS",
                            settings.server.context_tokens
                            if settings.server.context_tokens is not None
                            else DEFAULT_CONTEXT_TOKENS),
                        help="Context window to plan against; history is summarised "
                             "at 80%% of it. 0 disables compaction.")
    parser.add_argument("--system-prompt", default=None)
    parser.add_argument("--tools", default=None)
    parser.add_argument("--verbose", action="store_true", help="Log every request")
    parser.add_argument("--no-auth", action="store_true",
                        help="Compatibility flag. The web UI always signs in through "
                             "/login now; the bearer token stays required by agentctl.")
    parser.add_argument("--allow-host", action="append",
                        default=list(settings.server.allow_hosts),
                        metavar="NAME[:PORT]",
                        help="Extra Host header to accept, for a proxy in front "
                             "(repeatable; default from config/server.json)")
    args = parser.parse_args(argv)
    # Detail lines (compaction numbers, request logs) follow the same flag.
    set_verbose(args.verbose)

    # Read before the bind, so a malformed client file is an error at startup
    # rather than a login page that has quietly lost its Google door.
    try:
        google = oauth.load(redirect=settings.google.redirect,
                            client_id=settings.google.client_id,
                            client_secret=settings.google.client_secret)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.host in {"0.0.0.0", "::", "[::]", ""}:
        if google is None:
            print("warning: binding every interface exposes a login page with no "
                  "passwords; anyone who can reach this port can pick a user and run "
                  "tools in this workspace", file=sys.stderr)
        else:
            print("warning: binding every interface exposes the agent to anyone on "
                  "the network who can sign in with Google. TLS is not terminated "
                  "here: put the proxy in front and let only it reach this port",
                  file=sys.stderr)
    elif args.no_auth:
        print("warning: --no-auth: the web UI still signs in through /login, which "
              "has no passwords yet", file=sys.stderr)

    runtime = Runtime(args.runtime_dir or RUNTIME_DIR)
    try:
        lock = runtime.claim()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    activity = TurnActivity(
        quiet_seconds=settings.server.quiet_minutes * 60.0,
        state_path=runtime.dir / "activity-state.json",
    )

    agent_kwargs = dict(
        provider=args.provider,
        model=args.model,
        base_url=args.base_url,
        api_key=args.api_key,
        max_steps=args.max_steps,
        workspace=args.workspace,
        system_prompt=args.system_prompt,
        tools=args.tools,
        stream=not args.no_stream,
    )
    try:
        built = build_agent(**agent_kwargs)
        extract_factory = extract_provider_factory(
            settings, provider=args.provider, model=args.model,
            base_url=args.base_url, api_key=args.api_key)
        # The scheduler's agent, and only the scheduler's: its own profile
        # (`agents/cron/agent.json`), because a job is one instruction to carry
        # out and the chat persona gets in the way of that. Same provider, no
        # streaming (nobody is watching a background job).
        cron_built = build_agent(
            **{**agent_kwargs, "agent": "cron", "system_prompt": None,
               "stream": False}
        )
        cron_agent = cron_built.agent
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        lock.close()
        return 2

    migrate_legacy(PROJECT_ROOT, runtime.dir, USERS_DATA_ROOT)
    userdata = UserData(USERS_DATA_ROOT)
    userdata.ensure(OPERATOR_ID)
    # Built before `make_chat` because a user's context budget is read from it
    # the first time that user's chat is built. `make_server` gets this same
    # store, so an OAuth callback's upsert is seen by the next chat.
    users = UserStore(USERS_PATH, seed=[] if google else None)
    # Which chats each user has. A user with a transcript from before this
    # file existed gets it as their first chat, so nobody's history is left
    # unlisted on disk; `list` is what makes that happen, once per user.
    chats_index = ChatIndex(userdata.root,
                            legacy=userdata.has_legacy_transcript)
    # The operator's chat is built below, before any page asks for it, so its
    # id goes into the list now: otherwise the first request finds no chat and
    # makes a second, empty one beside the running session.
    chats_index.ensure(OPERATOR_ID, OPERATOR_ID)

    def context_budget(chat_id: str, provider) -> tuple[int, str]:
        """The window this user's session plans against, and where it came from.

        `maxContext` on the user record is the window itself: compaction fires
        at 80% of it, like `--context-tokens`. A number pins it; `"max"` asks
        the model server what it reports for the loaded model at session
        start, so a model swap needs no edit here; an absent field keeps the
        server's budget. 0 turns compaction off for that user, as the flag
        does. The lookup is best effort: an endpoint that cannot answer falls
        back to the server budget with a warning rather than failing a login.
        """
        wanted = (users.get(chat_id) or {}).get("maxContext")
        if wanted == "max":
            spec = model_context(
                getattr(provider, "base_url", ""),
                getattr(provider, "model", ""),
                getattr(provider, "api_key", ""),
            )
            if spec:
                return spec, "maxContext max (model reports)"
            print(f"warning: {chat_id}: the model server reported no context "
                  f"window; using --context-tokens {args.context_tokens:,}",
                  file=sys.stderr)
            return args.context_tokens, "server default (model spec missing)"
        if isinstance(wanted, int):
            return wanted, f"maxContext {wanted:,}"
        return args.context_tokens, "server default"

    # Gmail mailboxes: one OAuth client copy (redirect `/gmail/google`) and
    # one token per signed-in user under `users/<user>/gmail/`. Old files in
    # `.miniagent/gmail/` and single-mailbox files move into that layout once.
    # Built before `make_chat` so each chat can bind the `gmail_search` tool.
    legacy_gmail_user = settings.gmail.user or OPERATOR_ID
    gmail_redirect = (settings.gmail.redirect
                      or (google.origin + GMAIL_STATE_PATH if google else None))
    gmail_client = None
    gmail_accounts = None
    if google is not None and gmail_redirect:
        gmail_client = gmail_with_redirect(google, gmail_redirect)
        gmail_accounts = GmailAccounts(
            userdata.root, client=gmail_client,
            legacy_token=runtime.dir / "gmail.json",
            legacy_state=runtime.dir / "gmail-state.json",
            legacy_user=legacy_gmail_user,
            legacy_dir=runtime.dir / "gmail",
        )

    def is_admin_user(user_id: str) -> bool:
        """The operator and users flagged admin keep the whole workspace."""
        if user_id == OPERATOR_ID:
            return True
        return bool((users.get(user_id) or {}).get("admin"))

    def group_stores_for(user_id: str) -> dict[str, KnowledgeStore]:
        """The shared knowledge stores for every group this user is in."""
        return {
            group.key: KnowledgeStore(userdata.group_knowledge(group.key))
            for group in groups_for(user_id, settings.knowledge.groups)
        }

    # Universal to-do lists: one shared database at <root>/todo/todos.db by
    # default. Family scope defaults to members of `knowledge.groups` entries
    # whose type is "family" (for example the `sbhome` group); with no such
    # group, every account in users.json counts as family.
    def todo_family_users() -> list[str]:
        members: list[str] = []
        family_groups = [
            group for group in settings.knowledge.groups
            if str(group.type or "").strip().lower() == "family"
        ]
        if family_groups:
            for group in family_groups:
                members.extend(group.users)
        else:
            members.extend(str(user["id"]) for user in users.all())
        return members

    def todo_db_file() -> Path:
        raw = settings.todo.db_path
        if raw:
            candidate = Path(raw)
            return candidate if candidate.is_absolute() else PROJECT_ROOT / candidate
        return PROJECT_ROOT / "todo" / "todos.db"

    todo_service: TodoService | None = None
    if settings.todo.enabled:
        todo_service = TodoService(
            todo_db_file(), family_users=todo_family_users)

    def make_chat(chat_id: str, seeded: BuiltAgent | None = None) -> Chat:
        """Build one chat's agent, conversation and uploads.

        A fresh `build_agent` per chat is what keeps the conversations apart:
        `Agent.messages` is the conversation, so sharing an agent would share
        the transcript. The operator reuses the agent built above.
        """
        source = seeded if seeded is not None else build_agent(**agent_kwargs)
        agent = source.agent
        # The chat id names its owner: `alice` for a chat that predates the
        # list, `alice/3f9a1c2b` for one made since. Everything that is per
        # person (context budget, reasoning level) reads the owner.
        user_id = owner_of(chat_id)
        # Per-user behavior preferences (users/<user>/user_prompt.md) are
        # appended to the main chat's system prompt on every request.
        agent.system_prompt_extra = prompt_extra(
            userdata, user_id, settings.user_prompt)
        # Tell the model which signed-in user it is acting for. The id is
        # derived from the chat id, not from model output, and travels in the
        # live context so it never enters the saved transcript.
        before_user = agent.live_context

        def live_with_user_id():
            base = before_user() if before_user is not None else None
            return append_live(base, user_line(user_id))

        agent.live_context = live_with_user_id
        # Sub-agents started from this chat's toolbox get the same user id.
        # A normal user gets only their own folders and a bwrap sandbox;
        # admin and operator keep the whole workspace as before.
        apply_user_scope(agent.toolbox, args.workspace, user_id,
                         is_admin_user(user_id), settings.knowledge.groups)
        # Everything personal lives in users/<owner>/; uploads are per chat,
        # so an id from one user is not even a filename in another's.
        uploads = UploadStore(userdata.uploads(chat_id))
        # The transcript holds references; the harness asks the store for bytes
        # only while building a request, where base64 is unavoidable.
        agent.image_data = uploads.data_url
        agent.document_parts = uploads.document_parts
        # The agent profile's tool list decides which per-chat tools the
        # toolbox gets; None means it allows every tool.
        allowed = source.allowed_tools
        # User-global knowledge: the store is shared by every chat of this
        # user, while the service carries this chat's id for provenance and
        # binds the knowledge tools the profile allows. The profile's
        # `inject_knowledge` flag controls the prompt block.
        knowledge = KnowledgeService(
            KnowledgeStore(userdata.knowledge(user_id)),
            extract_factory(), chat_id, agent,
            settings=settings.knowledge,
            history=lambda: read_chat_history(userdata, chat_id),
            checkpoints=CheckpointStore(userdata.knowledge(user_id)),
            activity=activity,
            group_stores=group_stores_for(user_id),
        )
        bind_knowledge_tools(agent.toolbox, knowledge, allowed=allowed)
        if source.inject_knowledge:
            before_knowledge = agent.live_context

            def live_with_knowledge():
                base = before_knowledge() if before_knowledge is not None else None
                return compose_live(base, knowledge.injection())

            agent.live_context = live_with_knowledge
        # Dated records live in one SQLite file per user, beside knowledge.
        # They have no prompt injection; the agent reads them through tools.
        bind_record_tools(agent.toolbox,
                          RecordStore(userdata.records(user_id)),
                          allowed=allowed)
        # Skills keep their own data under skills/<skill>/data/<user>/.
        # Uploaded TCX files resolve through this chat's upload store.
        if settings.skills.enabled:
            bind_skill_tools(
                agent.toolbox, user_id=user_id,
                settings=settings.skills, skills_root=SKILLS_DIR,
                resolve_attachment=uploads.file,
                workspace=args.workspace, allowed=allowed,
            )
            catalog = skill_catalog(settings.skills, SKILLS_DIR)
            if catalog and (allowed is None or "read_skill" in allowed):
                before_skills = agent.live_context

                def live_with_skills():
                    base = before_skills() if before_skills is not None else None
                    return append_live(base, catalog)

                agent.live_context = live_with_skills
        # Chat reminders are tasks in this user's cron schedule; the tool
        # writes only to that user's file and never touches another's.
        if allowed is None or "schedule_reminder" in allowed:
            bind_reminder_tool(
                agent.toolbox, userdata.cron(user_id) / "task.json",
                user_id=user_id, chat_id=chat_id,
                settings=settings.reminders,
            )
        # Universal to-do lists: thin tools over the shared todo database.
        # The signed-in user id comes from the chat owner, never the model.
        if todo_service is not None:
            bind_todo_tools(agent.toolbox, todo_service, user_id=user_id,
                            allowed=allowed)
        # On-demand mailbox tools: the user's own connected Gmail only.
        if gmail_accounts is not None:
            bind_gmail_tools(
                agent.toolbox, gmail_accounts,
                user_id=user_id, settings=settings.gmail,
                attachments_dir=userdata.gmail(user_id) / "attachments",
                allowed=allowed,
            )
        # SMB shares use the signed-in user's own secrets folder. Only admin
        # users get the tools; a normal user keeps the folder for later tools.
        if settings.tools.smb.enabled and is_admin_user(user_id):
            bind_smb_tools(
                agent.toolbox, settings=settings.tools.smb,
                root=userdata.secrets(user_id), allowed=allowed,
            )
        transcript_store = FileTranscriptStore(userdata.transcripts(user_id))
        conversation = Conversation(agent, chat_id, transcript_store)
        limit, why = context_budget(user_id, agent.provider)
        # The archive belongs to the user, beside that user's transcripts and
        # documents. A segment is split only when it would be more than ~1.5x
        # the window (bytes are ~4 per token).
        archive = Archive(userdata.memory(chat_id),
                          max_bytes=int(limit * 6) if limit > 0 else 0)
        # Tool schemas travel with every request but never live in `messages`;
        # the trigger measures them, so the compactor counts them in its
        # after-figure too and the before/after numbers stay comparable. The
        # counter is the model's own tokenizer when one is installed and the
        # model is mapped, else chars/4 — the same object the report uses.
        counter = counter_for(getattr(agent.provider, "model", None))
        overhead = counter.count(json.dumps(agent.toolbox.schemas()))
        compactor = (Compactor(agent.provider, limit, archive=archive,
                               overhead_tokens=overhead, counter=counter)
                     if limit > 0 else None)
        if chat_id != OPERATOR_ID:
            if compactor is None:
                log(f"context: {chat_id} {why}: compaction off")
            else:
                log(f"context: {chat_id} {why}: compacting at "
                    f"{compactor.trigger_tokens:,} of "
                    f"{compactor.limit_tokens:,} tokens "
                    f"({compactor.counter.label})")
        # Reasoning level: the user's record overrides the server's config,
        # which overrides the code default (Session's `low`). Same shape as
        # the context budget above: users.json is read at chat build, so an
        # operator edit applies when that user's chat is next (re)built.
        effort = (users.get(user_id) or {}).get("reasoning_effort") \
            or settings.server.reasoning_effort
        def name_first_chat(question: str, answer: str) -> None:
            """Name a chat after its first answer, on the session's own thread.

            The namer gets the model and the exchange and nothing else: no
            tools, no history. A title that cannot be made leaves the random
            placeholder in place, which is the name the chat already has.
            """
            title = suggest_title(agent.provider, question, answer)
            if title:
                chats_index.auto_title(user_id, chat_id, title)

        session = Session(agent, conversation=conversation, compactor=compactor,
                          archive=archive, reasoning_effort=effort,
                          # Use moves the chat to the top of the list.
                          on_turn=lambda: chats_index.touch(user_id, chat_id),
                          on_first_turn=name_first_chat,
                          knowledge=knowledge, activity=activity)
        # Keep the bytes the record still names and drop what a previous run
        # left behind. The record is the live window, the newest sealed segment
        # in the transcript file, and every older segment in the archive: an
        # attachment only an archived message points at must survive, or it
        # renders broken after a scroll-back. `Session.__init__` has already
        # rebuilt the context, so this scans the ready record.
        uploads.retain(session.attachment_ids())
        if conversation.messages:
            head = "resumed" if chat_id == OPERATOR_ID else f"resumed {chat_id}"
            # Two numbers, because they differ after a compaction: the file
            # keeps the newest segment plus the window, and the model is sent
            # the window only.
            print(f"{head}: {len(active_window(conversation.messages))} messages "
                  f"(context {len(agent.context_messages())}) "
                  f"from {transcript_store.path(chat_id)}", flush=True)
        return Chat(session, uploads)

    chats = ChatRegistry(make_chat)
    operator = make_chat(OPERATOR_ID, built)  # also validates the config files
    chats.add(OPERATOR_ID, operator)

    try:
        poker_service = PokerService(
            settings.poker, PROJECT_ROOT / "config" / "poker_player.json",
            runtime.dir / "poker_sessions.json")
        httpd = make_server(chats, args.host, args.port, verbose=args.verbose,
                            users=users, userdata=userdata,
                            knowledge_groups=settings.knowledge.groups,
                            logins=LoginStore(runtime.dir / "sessions.json"),
                            google=google, chats_index=chats_index,
                            gmail_client=gmail_client,
                            gmail_accounts=gmail_accounts,
                            pages_enabled=settings.pages.enabled,
                            poker=poker_service,
                            todo_api=(TodoApi(todo_service)
                                      if todo_service is not None else None),
                            todo_enabled=settings.todo.enabled,
                            welcome_delay=settings.server.welcome_delay)
    except OSError as exc:
        print(f"error: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        lock.close()
        return 1

    host, port = httpd.server_address[:2]
    # Built after the bind because `--port 0` only picks a port there. The guard
    # matters now that a cookie is a credential: a rebinding page cannot make a
    # browser present a `Host` name this server did not issue.
    extra_hosts = list(args.allow_host)
    if google is not None:
        # Google sends the browser back to the host in the registered redirect
        # URI, so this server has to answer to that name. Adding it here means
        # a public deployment needs no separate `--allow-host` to match.
        extra_hosts.append(google.host)
    if gmail_client is not None:
        extra_hosts.append(gmail_client.host)
    httpd.allowed_hosts = _allowed_hosts(host, port, extra_hosts)
    runtime.write_info(
        host=host,
        port=port,
        token=httpd.token,
        pid=os.getpid(),
        model=built.model,
        started_at=operator.session.started_at,
        # How this server was launched, so `agentctl restart` can carry over
        # flags `config/server.json` cannot express (config itself is re-read).
        flags=sys.argv[1:],
        version=1,
    )
    if operator.session.compactor is not None:
        log(f"context: compacting at "
            f"{operator.session.compactor.trigger_tokens:,} "
            f"of {operator.session.compactor.limit_tokens:,} tokens "
            f"({operator.session.compactor.counter.label})")
    print(f"users: {len(httpd.users.all())} can sign in at /login", flush=True)
    if google is not None:
        print(f"sign-in: Google ({google.redirect_uri})", flush=True)
    if host not in {"127.0.0.1", "localhost", "::1"} and not httpd.secure_cookies:
        print(f"warning: bound to {host} without TLS; the login page has no "
              f"password, so only do this behind a tunnel or a trusted network",
              file=sys.stderr)
    where = f"http://localhost:{port}/"
    if host in {"0.0.0.0", "::"}:
        lan = [name for name in _local_names()
               if name not in {"localhost", "127.0.0.1", "::1"}]
        if lan:
            where += " (LAN: " + ", ".join(f"http://{name}:{port}/" for name in lan) + ")"
    else:
        where = f"http://{host}:{port}/"
    print(f"ready: {where}  sign in at /login  pid {os.getpid()}", flush=True)

    # Proactive messages live in the same process as the conversations they
    # speak into. Remembering the previous tick is what turns "every 30
    # minutes" into "did we just cross 09:00", so the ticker is here rather
    # than in cron(8): it already has the sessions, and nobody has to log in
    # as a user to reach one.
    # A scheduled job names a user; its reply lands in that user's main
    # chat, the persistent conversation their page keeps.
    def main_chat_id(user_id: str) -> str:
        return (chats_index.main_id(user_id)
                or chats_index.list(user_id)[0]["id"])

    def knowledge_block(user_id: str, agent: Any, scope: str) -> str | None:
        """Read-only knowledge injection for a background agent run."""
        service = KnowledgeService(
            KnowledgeStore(userdata.knowledge(user_id)), None,
            f"{user_id}/{scope}", agent, settings=settings.knowledge,
            group_stores=group_stores_for(user_id),
        )
        return service.injection()

    cron_knowledge = (
        (lambda user_id, agent: knowledge_block(user_id, agent, "cron"))
        if cron_built.inject_knowledge else None
    )
    cron_toolboxes: dict[str, Any] = {}

    def cron_toolbox_for(user_id: str) -> Any:
        """The cron agent's toolbox for one job owner."""
        if is_admin_user(user_id):
            box = cron_agent.toolbox
            box.user_id = user_id
            return box
        box = cron_toolboxes.get(user_id)
        if box is None:
            user_built = build_agent(**{**agent_kwargs, "agent": "cron",
                                        "system_prompt": None, "stream": False})
            box = user_built.agent.toolbox
            apply_user_scope(box, args.workspace, user_id, False,
                             settings.knowledge.groups)
            cron_toolboxes[user_id] = box
        return box

    cron = Cron(userdata.root,
                runtime.dir / "cron-state.json", chats, httpd.users,
                operator=cron_agent,
                chat_id_of=main_chat_id,
                push=httpd.push_sender,
                knowledge_injection=cron_knowledge,
                activity=activity,
                toolbox_for=cron_toolbox_for)
    cron.start()

    # Knowledge catch-up is server-owned: it has no chat reply to deliver and
    # must not run as a cron agent turn. A startup pass covers messages from a
    # process that stopped before an idle timer fired; the daily pass is the
    # safety net for chats that never go quiet.
    catchup = None
    if (settings.knowledge.startup_catchup or settings.knowledge.daily_at
            or (settings.knowledge.cleanup_day
                and settings.knowledge.cleanup_at)):
        catchup = KnowledgeCatchup(
            userdata=userdata,
            chats_index=chats_index,
            chats=chats,
            provider_factory=extract_factory,
            settings=settings.knowledge,
            state_path=runtime.dir / "knowledge-state.json",
            activity=activity,
            workspace=args.workspace,
            tool_settings=settings.tools,
            is_admin=is_admin_user,
        )
        catchup.start()

    # The email pollers: one thread per connected user, off until a mailbox
    # connects. Each user has their own token, cursor, records, reminders and
    # main-chat notification target.
    email_manager = None
    if gmail_client is not None and gmail_accounts is not None:
        gmail_interval = (parse_interval(settings.gmail.poll)
                          or GMAIL_DEFAULT_INTERVAL)
        gmail_triage_interval = (parse_interval(settings.gmail.triage)
                                 or GMAIL_MODEL_INTERVAL)
        provider_factory = subagent_provider_factory(
            provider=args.provider, model=args.model,
            base_url=args.base_url, api_key=args.api_key)

        def build_email_service(user_id: str) -> EmailService:
            tokens = gmail_accounts.store(user_id)
            state = GmailState(gmail_accounts.state_path(user_id))
            schedule_path = userdata.cron(user_id) / "task.json"
            triager = EmailTriager(
                provider_factory=provider_factory,
                workspace=Path(args.workspace),
                user_id=user_id,
                knowledge_injection=lambda agent, uid=user_id:
                    knowledge_block(uid, agent, "email"),
                log=log,
            )

            def email_send(text: str, user: str = user_id) -> bool:
                try:
                    chat = chats.get(main_chat_id(user))
                    result = chat.session.say(text, stop_reason="scheduled")
                    return bool(result.get("ok"))
                except Exception as exc:  # noqa: BLE001 - a notification must not kill the poller
                    log(f"gmail: could not post notification for {user}: "
                        f"{type(exc).__name__}: {exc}")
                    return False

            def email_push(text: str, user: str = user_id) -> None:
                try:
                    chat_id = main_chat_id(user)
                    if httpd.push_sender is not None:
                        httpd.push_sender.notify(user, "Franky", text,
                                                 url=f"/?chat={chat_id}",
                                                 tag=f"franky-chat:{chat_id}")
                except Exception as exc:  # noqa: BLE001 - push is best effort
                    log(f"gmail: notification push failed: "
                        f"{type(exc).__name__}: {exc}")

            notifier = Notifier(state, email_send, email_push)
            warned = {"sent": False}

            def email_auth_failed() -> None:
                if warned["sent"]:
                    return
                warned["sent"] = True
                notifier.notify(
                    f"gmail-auth-failed:{int(time.time())}",
                    "Gmail access has stopped working. Click the Gmail icon "
                    "to connect your mailbox again.",
                )

            return EmailService(
                client=GmailClient(tokens.access_token, tokens.expire_access),
                state=state,
                records=build_default_records(user_id, userdata.root),
                queue=EmailQueue(state.path.with_name("queue.json")),
                triager=triager,
                notifier=notifier,
                schedule_path=schedule_path,
                user_id=user_id,
                interval=gmail_interval,
                model_interval=gmail_triage_interval,
                log=log,
                on_auth_error=email_auth_failed,
                activity=activity,
            )

        email_manager = GmailManager(gmail_accounts, build_email_service, log=log)
        httpd.email_manager = email_manager
        started = email_manager.start_connected()
        if started:
            print(f"gmail: polling {len(started)} mailbox(es) every "
                  f"{int(gmail_interval)}s; model triage every "
                  f"{int(gmail_triage_interval)}s: {', '.join(started)}",
                  flush=True)
        else:
            print(f"gmail: no mailbox connected; a signed-in user can connect "
                  f"at {gmail_redirect}", flush=True)

    stopping = {"count": 0}

    def on_signal(signum, frame):  # noqa: ARG001
        stopping["count"] += 1
        # A second Ctrl-C means "now": waiting for a slow model is a fair
        # request, but it must also be possible to give up on it.
        now = stopping["count"] > 1
        print(f"{'stopping' if not now else 'stopping now'} (signal {signum})",
              file=sys.stderr, flush=True)
        threading.Thread(target=httpd.stop, args=(now,), daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    try:
        httpd.serve_forever(poll_interval=0.2)
    finally:
        if email_manager is not None:
            email_manager.stop_all()
        if catchup is not None:
            catchup.stop()
        cron.stop()
        chats.close()
        httpd.server_close()
        runtime.clear()
        lock.close()  # releases the flock, so the next start can claim it
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
