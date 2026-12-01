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

Auth is a bearer token minted at startup and written to `.miniagent/server.json`.
It covers the whole surface, `run_python` included: the tools execute arbitrary
code in this workspace, so the token is not decoration. `--no-auth` drops the
token for the browser UI and replaces it with two weaker rules: bind one LAN
address (never a wildcard), and answer only to `Host` names the server issued.
Neither is a security boundary — it is a trust-the-network switch. There is no
TLS; use a tunnel or WireGuard for anything that leaves the machine.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import signal
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from .app import build_agent
from .attachments import (
    DOC_MODES,
    MAX_TURN_FILES,
    MAX_TURN_IMAGES,
    AttachmentError,
    UploadStore,
    capabilities,
)
from .compaction import DEFAULT_CONTEXT_TOKENS, Compactor
from .config import PROJECT_ROOT, ConfigError
from .conversation import Conversation, FileTranscriptStore
from .session import Session

RUNTIME_DIR = PROJECT_ROOT / ".miniagent"
WEB_DIR = Path(__file__).resolve().parent / "web"
WEB_INDEX = WEB_DIR / "index.html"
# Static files the page is allowed to ask for. An allowlist, not a directory
# walk: there is no path from a request to a file it does not name here.
WEB_ASSETS = {
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    # The installed-app trio. The manifest and icons are what make the page
    # installable; `sw.js` is served from the root so its scope is the whole
    # site (a worker under `/icons/` would only control that folder).
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/sw.js": ("sw.js", "text/javascript; charset=utf-8"),
    "/icons/icon-192.png": ("icons/icon-192.png", "image/png"),
    "/icons/icon-512.png": ("icons/icon-512.png", "image/png"),
    "/icons/icon-maskable-512.png": ("icons/icon-maskable-512.png", "image/png"),
    "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
}
HEARTBEAT = 15.0  # SSE comment interval; also how fast a dead peer is noticed

# Body caps. A turn carries text and image ids; an upload is the one request
# that carries bytes, and base64 costs about a third more than the file itself.
BODY_LIMIT = 1_000_000
UPLOAD_LIMIT = 12_000_000


class _TooLarge(Exception):
    """The request body is bigger than its route allows."""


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

    session: Session
    uploads: UploadStore
    token: str
    verbose: bool
    no_auth: bool = False
    allowed_hosts: set[str] | None = None

    def stop(self, now: bool = False) -> None:
        # Graceful by default: a turn in flight is allowed to finish, because
        # there is nothing to abort it with and a half turn is not resumable.
        if not now:
            self.session.wait_idle(120)
        self.shutdown()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # no chunking; SSE ends when the socket does
    server_version = "miniagent/0.1"

    # -- plumbing ----------------------------------------------------------- #

    def log_message(self, fmt: str, *args) -> None:
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    @property
    def session(self) -> Session:
        return self.server.session  # type: ignore[attr-defined]

    @property
    def uploads(self) -> UploadStore:
        return self.server.uploads  # type: ignore[attr-defined]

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

    def _authorized(self) -> bool:
        if getattr(self.server, "no_auth", False):
            return True
        return self._bearer()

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

    def _index(self) -> None:
        """The page itself, read from disk per request so editing it needs no restart."""
        try:
            body = WEB_INDEX.read_bytes()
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
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})
        url = urlsplit(self.path)
        if url.path in {"/", "/index.html"}:
            return self._index()
        if url.path in WEB_ASSETS:
            return self._asset(url.path)
        if url.path == "/capabilities":
            # The page's format list and limits come from here, so it never
            # keeps a second copy of what the server can read.
            return self._json(200, capabilities())
        if url.path == "/transcript":
            return self._json(200, self.session.transcript())
        if url.path == "/status":
            return self._json(200, self.session.status())
        if url.path == "/events":
            return self._events(url.query)
        if url.path.startswith("/image/"):
            return self._image(url.path[len("/image/"):])
        if url.path.startswith("/file/"):
            return self._file(url.path[len("/file/"):])
        self._json(404, {"error": "not_found", "path": url.path})

    def _asset(self, route: str) -> None:
        """One static file from the allowlist above."""
        name, mime = WEB_ASSETS[route]
        try:
            body = (WEB_DIR / name).read_bytes()
        except OSError:
            return self._json(404, {"error": "asset_missing", "path": name})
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

    def _events(self, query: str) -> None:
        try:
            since = int(parse_qs(query).get("since", ["0"])[0])
        except ValueError:
            since = 0
        sub = self.session.subscribe(since)

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        try:
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            while not sub.closed:
                records, gap = sub.next_batch(HEARTBEAT)
                if gap is not None:
                    record = {"seq": gap, "event": "gap"}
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

    def do_POST(self) -> None:  # noqa: N802
        if not self._host_allowed():
            return self._json(403, {"error": "forbidden_host"})
        if not self._authorized():
            return self._json(401, {"error": "unauthorized"})

        url = urlsplit(self.path)
        route = url.path
        try:
            body = self._body(UPLOAD_LIMIT if route == "/upload" else BODY_LIMIT)
        except _TooLarge as exc:
            return self._json(413, {"error": "too_large", "message": str(exc)})
        if body is None:
            return self._json(400, {"error": "bad_json"})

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

        if route == "/turn":
            # With no token there is no lease to check: the turn itself is the
            # lock (`start_turn` refuses while one is running), and a browser
            # tab that reloads must not have to take anything over.
            if not self.server.no_auth and not self.session.verify(lease):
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

        if route == "/reset":
            if not self.server.no_auth and not self.session.verify(lease):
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
            self.session.begin_shutdown()
            self._json(202, {
                "mode": "now" if now else "graceful",
                "turn_active": self.session.busy,
            })
            self.wfile.flush()
            threading.Thread(
                target=self.server.stop, args=(now,), name="stop", daemon=True
            ).start()
            return

        self._json(404, {"error": "not_found", "path": route})


def make_server(
    session: Session,
    host: str = "127.0.0.1",
    port: int = 8765,
    token: str | None = None,
    verbose: bool = False,
    no_auth: bool = False,
    uploads: UploadStore | None = None,
) -> _Server:
    httpd = _Server((host, port), Handler)
    httpd.session = session
    httpd.uploads = uploads or UploadStore(RUNTIME_DIR / "uploads")
    httpd.token = token or secrets.token_urlsafe(32)
    httpd.verbose = verbose
    httpd.no_auth = no_auth
    return httpd


_PORT_SUFFIX = re.compile(r":\d+$")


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


def _allowed_hosts(host: str, port: int, extra: list[str]) -> set[str]:
    """Every `Host` this server answers to: what it bound, plus how you reach it."""
    names = [host, "localhost", "127.0.0.1", "::1", socket.gethostname()]
    return {_host_entry(name, port) for name in names + list(extra) if name}


# --------------------------------------------------------------------------- #
# Process lifecycle
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m miniagent.server",
        description="Run the agent as a server with one long-lived session.",
    )
    parser.add_argument("--host", default="127.0.0.1",
                        help="Bind address (default 127.0.0.1; no TLS, so keep it local)")
    parser.add_argument("--port", type=int, default=8765, help="0 picks a free port")
    parser.add_argument("--runtime-dir", default=None)
    parser.add_argument("--provider", choices=["ollama", "openai"], default="ollama")
    parser.add_argument("--model", default=os.environ.get("MINIAGENT_MODEL"))
    parser.add_argument("--base-url", default=os.environ.get("MINIAGENT_BASE_URL"))
    parser.add_argument("--api-key",
                        default=os.environ.get("MINIAGENT_API_KEY")
                        or os.environ.get("OPENAI_API_KEY"))
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--no-stream", action="store_true")
    parser.add_argument("--context-tokens", type=int,
                        default=os.environ.get("MINIAGENT_CONTEXT_TOKENS",
                                               DEFAULT_CONTEXT_TOKENS),
                        help="Context window to plan against; history is summarised "
                             "at 80%% of it. 0 disables compaction.")
    parser.add_argument("--system-prompt", default=None)
    parser.add_argument("--tools", default=None)
    parser.add_argument("--verbose", action="store_true", help="Log every request")
    parser.add_argument("--no-auth", action="store_true",
                        help="Serve the web UI with no token (trusted network only; "
                             "refuses to bind a wildcard address)")
    parser.add_argument("--allow-host", action="append", default=[], metavar="NAME[:PORT]",
                        help="Extra Host header to accept in no-auth mode (repeatable)")
    args = parser.parse_args(argv)

    if args.no_auth and args.host in {"0.0.0.0", "::", "[::]", ""}:
        print("error: --no-auth will not bind every interface; pass the address "
              "the UI should be reachable on", file=sys.stderr)
        return 2
    if args.no_auth:
        print("warning: --no-auth: anything that can reach this port can run tools "
              "in this workspace", file=sys.stderr)

    runtime = Runtime(args.runtime_dir or RUNTIME_DIR)
    try:
        lock = runtime.claim()
    except RuntimeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        built = build_agent(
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
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        lock.close()
        return 2

    agent = built.agent
    uploads = UploadStore(runtime.dir / "uploads")
    # The transcript holds references; the harness asks the store for bytes only
    # while building a request, which is the one place base64 is unavoidable.
    agent.image_data = uploads.data_url
    agent.document_parts = uploads.document_parts
    # One chat, one file: loaded here, rewritten at the end of every turn.
    transcripts = FileTranscriptStore(runtime.dir / "transcripts")
    conversation = Conversation(agent, "default", transcripts)
    # Keep the bytes the restored transcript still names and drop what a
    # previous run left behind — nothing can reach those any more.
    uploads.retain(conversation.attachment_ids())
    compactor = None
    if args.context_tokens > 0:
        compactor = Compactor(agent.provider, args.context_tokens)
    session = Session(agent, conversation=conversation, compactor=compactor)
    try:
        httpd = make_server(session, args.host, args.port, verbose=args.verbose,
                            no_auth=args.no_auth, uploads=uploads)
    except OSError as exc:
        print(f"error: cannot bind {args.host}:{args.port}: {exc}", file=sys.stderr)
        lock.close()
        return 1

    host, port = httpd.server_address[:2]
    if args.no_auth:
        # Built after the bind because `--port 0` only picks a port there.
        httpd.allowed_hosts = _allowed_hosts(host, port, args.allow_host)
    runtime.write_info(
        host=host,
        port=port,
        token=httpd.token,
        pid=os.getpid(),
        model=built.model,
        started_at=session.started_at,
        # How this server was launched, so `agentctl restart` can relaunch it
        # the same way instead of falling back to `start`'s defaults.
        flags=sys.argv[1:],
        version=1,
    )
    if conversation.messages:
        where = transcripts.path("default")
        print(f"resumed: {len(conversation.messages)} messages from {where}",
              flush=True)
    if compactor is not None:
        print(f"context: compacting at {compactor.trigger_tokens:,} "
              f"of {compactor.limit_tokens:,} tokens", flush=True)
    if host not in {"127.0.0.1", "localhost", "::1"}:
        print(f"warning: bound to {host} without TLS; only do this behind a "
              f"tunnel or a trusted network", file=sys.stderr)
    if args.no_auth:
        print(f"ready: http://{host}:{port}/  no auth  pid {os.getpid()}", flush=True)
    else:
        print(f"ready: http://{host}:{port}  pid {os.getpid()}", flush=True)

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
        session.close()
        httpd.server_close()
        runtime.clear()
        lock.close()  # releases the flock, so the next start can claim it
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
