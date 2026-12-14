"""A headless Chrome, driven over the DevTools Protocol with no dependencies.

Two objects:

* `Chrome` owns the process: a throwaway profile under `/tmp`, a debugging port
  Chrome picks, and a clean shutdown (including the profile, so no cookie from
  one browsing task reaches the next).
* `Page` owns one tab: a WebSocket to its DevTools endpoint, and the handful of
  operations the sub-agent can ask for.

The protocol is plain JSON over WebSocket. Every command gets an `id`, and the
reply carries the same `id`; events (no `id`) are interleaved and ignored here,
because waiting for a page by polling `document.readyState` is simpler and more
robust than racing a navigation event. `Page.call` is therefore the whole
transport.

Everything fails as `BrowserError` with a sentence the model can act on.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from ..errors import BrowserError
from .snapshot import SNAPSHOT_JS, format_snapshot
from .ws import WebSocket, WebSocketError, WebSocketTimeout

LAUNCH_TIMEOUT = 15.0
CLOSE_TIMEOUT = 5.0


class Chrome:
    """A Chrome process with a temporary profile and a debugging port."""

    def __init__(self, executable: str, headless: bool = True,
                 launch_timeout: float = LAUNCH_TIMEOUT) -> None:
        self.executable = executable
        self.headless = headless
        self.launch_timeout = launch_timeout
        self.port: int | None = None
        self._process: subprocess.Popen | None = None
        self._profile: Path | None = None
        self._log = None

    # -- lifecycle ---------------------------------------------------------- #

    def __enter__(self) -> "Chrome":
        self.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.stop()

    def start(self) -> None:
        profile = Path(tempfile.mkdtemp(prefix="miniagent-chrome-"))
        self._profile = profile
        self._log = open(profile / "chrome.log", "wb")
        args = [
            self.executable,
            f"--user-data-dir={profile}",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-extensions",
            "--disable-sync",
            "--disable-breakpad",
            "--mute-audio",
            "--hide-scrollbars",
            "--window-size=1280,900",
        ]
        if self.headless:
            # `new` is the current headless mode; plain `--headless` is the
            # old one, still accepted by older Chrome builds.
            args.append("--headless=new")
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            # Chrome refuses to run as root with its sandbox on, and /dev/shm
            # is small in containers. Both only matter when we are root.
            args.extend(["--no-sandbox", "--disable-dev-shm-usage"])
        args.append("about:blank")

        try:
            self._process = subprocess.Popen(
                args, stdin=subprocess.DEVNULL,
                stdout=self._log, stderr=self._log,
            )
        except OSError as exc:
            self.stop()
            raise BrowserError(f"could not start {self.executable}: {exc}") from None

        port_file = profile / "DevToolsActivePort"
        deadline = time.monotonic() + self.launch_timeout
        while time.monotonic() < deadline:
            if self._process.poll() is not None:
                message = f"the browser exited during startup ({self._tail()})"
                self.stop()
                raise BrowserError(message)
            try:
                first = port_file.read_text(encoding="utf-8").splitlines()[0]
                self.port = int(first.strip())
                return
            except (OSError, ValueError, IndexError):
                time.sleep(0.1)
        message = (f"the browser did not open a debugging port within "
                   f"{self.launch_timeout:.0f}s ({self._tail()})")
        self.stop()
        raise BrowserError(message)

    def stop(self) -> None:
        """Terminate the browser and delete its profile. Safe to call twice."""
        process = self._process
        self._process = None
        if process is not None and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=CLOSE_TIMEOUT)
            except subprocess.TimeoutExpired:
                process.kill()
                try:
                    process.wait(timeout=CLOSE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass
        if self._log is not None:
            try:
                self._log.close()
            except OSError:
                pass
            self._log = None
        if self._profile is not None:
            shutil.rmtree(self._profile, ignore_errors=True)
            self._profile = None

    def page_websocket(self) -> str:
        """Open one new tab and return the WebSocket URL of its DevTools endpoint."""
        if self.port is None:
            raise BrowserError("the browser has not started")
        # `/json/new` takes the URL as the query string and requires PUT on
        # recent Chrome; older builds accepted GET too.
        data = _http_json(f"http://127.0.0.1:{self.port}/json/new?about:blank")
        url = data.get("webSocketDebuggerUrl")
        if not isinstance(url, str) or not url:
            raise BrowserError("the browser did not return a page debugging URL")
        return url

    def _tail(self) -> str:
        """The last thing Chrome wrote, for a startup failure message."""
        if self._profile is None:
            return "no log"
        try:
            raw = (self._profile / "chrome.log").read_bytes()[-1200:]
        except OSError:
            return "no log"
        lines = [line.strip() for line in raw.decode("utf-8", "replace").splitlines()]
        return " / ".join(line for line in lines if line)[-500:] or "no log"


def _http_json(url: str, timeout: float = 10.0) -> dict:
    """One request to Chrome's local HTTP endpoints. PUT, because /json/new needs it."""
    request = urllib.request.Request(url, method="PUT")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except (urllib.error.URLError, OSError) as exc:
        raise BrowserError(f"could not talk to the browser: {exc}") from None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise BrowserError("the browser returned an unreadable reply") from None
    if not isinstance(data, dict):
        raise BrowserError("the browser returned an unexpected reply")
    return data


# --------------------------------------------------------------------------- #
# One tab
# --------------------------------------------------------------------------- #

# Keys the model is likely to name, mapped to the fields a real key event has.
_KEYS = {
    "Enter": (13, "Enter", "\r"),
    "Tab": (9, "Tab", "\t"),
    "Escape": (27, "Escape", ""),
    "Backspace": (8, "Backspace", ""),
    "ArrowUp": (38, "ArrowUp", ""),
    "ArrowDown": (40, "ArrowDown", ""),
    "PageDown": (34, "PageDown", ""),
    "PageUp": (33, "PageUp", ""),
}


class Page:
    """One tab: navigate, read, click, type, scroll, back."""

    def __init__(self, websocket_url: str, timeout: float = 30.0,
                 max_page_chars: int = 6000, user_agent: str = "",
                 headers: dict[str, str] | None = None) -> None:
        self.websocket_url = websocket_url
        self.timeout = timeout
        self.max_page_chars = max_page_chars
        self.user_agent = user_agent
        self.headers = dict(headers or {})
        self._ws: WebSocket | None = None
        self._next_id = 0

    def __enter__(self) -> "Page":
        self.connect()
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def connect(self) -> None:
        parts = urlsplit(self.websocket_url)
        if not parts.hostname or not parts.port:
            raise BrowserError(f"not a usable debugging URL: {self.websocket_url}")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            ws = WebSocket.connect(parts.hostname, parts.port, path, timeout=self.timeout)
        except (WebSocketError, OSError) as exc:
            raise BrowserError(f"could not connect to the page: {exc}") from None
        self._ws = ws
        try:
            self.call("Page.enable")
            self.call("Runtime.enable")
            # Applied before the first navigation, because a site decides what
            # to serve from the headers on the first request. Deliberately
            # only these two knobs: a UA override and extra request headers.
            if self.user_agent:
                self.call("Emulation.setUserAgentOverride",
                          {"userAgent": self.user_agent})
            if self.headers:
                self.call("Network.enable")
                self.call("Network.setExtraHTTPHeaders",
                          {"headers": self.headers})
        except Exception:
            ws.close()
            self._ws = None
            raise

    def close(self) -> None:
        if self._ws is not None:
            self._ws.close()
            self._ws = None

    # -- transport ---------------------------------------------------------- #

    def call(self, method: str, params: dict | None = None,
             timeout: float | None = None) -> dict:
        """Send one CDP command and wait for its reply, ignoring events."""
        if self._ws is None:
            raise BrowserError("the page is not connected")
        self._next_id += 1
        command_id = self._next_id
        try:
            self._ws.send_json({"id": command_id, "method": method,
                                "params": params or {}})
        except (WebSocketError, OSError) as exc:
            raise BrowserError(f"the browser connection failed: {exc}") from None

        budget = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + budget
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BrowserError(f"the browser did not answer {method} within {budget:.0f}s")
            try:
                message = json.loads(self._ws.recv_text(timeout=remaining))
            except WebSocketTimeout:
                raise BrowserError(
                    f"the browser did not answer {method} within {budget:.0f}s"
                ) from None
            except (WebSocketError, OSError) as exc:
                raise BrowserError(f"the browser connection failed: {exc}") from None
            if message.get("id") != command_id:
                continue  # an event, or the reply to a command we stopped waiting for
            error = message.get("error")
            if error:
                detail = error.get("message") if isinstance(error, dict) else str(error)
                raise BrowserError(f"{method} failed: {detail}")
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    def evaluate(self, expression: str, timeout: float | None = None):
        """Run an expression in the page and return its JSON value."""
        result = self.call("Runtime.evaluate", {
            "expression": expression,
            "returnByValue": True,
            "awaitPromise": False,
            "userGesture": True,
        }, timeout=timeout)
        details = result.get("exceptionDetails")
        if details:
            text = (details.get("exception") or {}).get("description") or details.get("text")
            raise BrowserError(f"page script failed: {text or 'unknown error'}")
        return (result.get("result") or {}).get("value")

    # -- actions ------------------------------------------------------------ #

    def navigate(self, url: str) -> str:
        target = normalize_url(url)
        result = self.call("Page.navigate", {"url": target})
        error = result.get("errorText")
        if error:
            raise BrowserError(f"could not open {target}: {error}")
        ready = self._wait_ready()
        note = f"opened {target}"
        if not ready:
            note += " (the page is still loading)"
        return note + "\n\n" + self.snapshot()

    def snapshot(self) -> str:
        data = self.evaluate(SNAPSHOT_JS)
        return format_snapshot(data, self.max_page_chars)

    def click(self, element_id: int) -> str:
        wanted = _element_id(element_id)
        script = f"""
        (() => {{
          const el = document.querySelector('[data-mi-id="{wanted}"]');
          if (!el) return 'missing';
          el.scrollIntoView({{block: 'center'}});
          el.click();
          return 'clicked';
        }})()
        """
        try:
            outcome = self.evaluate(script)
        except BrowserError as exc:
            # A click that starts a navigation can destroy the execution
            # context before the reply lands. That is not a failed click.
            if "context" not in str(exc).lower() and "destroyed" not in str(exc).lower():
                raise
            outcome = "clicked"
        if outcome != "clicked":
            raise BrowserError(
                f"no element with id {wanted} on this page; take a new snapshot"
            )
        self._settle()
        return f"clicked [{wanted}]\n\n" + self.snapshot()

    def type_text(self, element_id: int, text: str, submit: bool = False) -> str:
        wanted = _element_id(element_id)
        focus = f"""
        (() => {{
          const el = document.querySelector('[data-mi-id="{wanted}"]');
          if (!el) return false;
          el.scrollIntoView({{block: 'center'}});
          el.focus();
          if (typeof el.select === 'function') el.select();
          return true;
        }})()
        """
        if not self.evaluate(focus):
            raise BrowserError(
                f"no element with id {wanted} on this page; take a new snapshot"
            )
        self.call("Input.insertText", {"text": str(text)})
        note = f"typed {len(str(text))} chars into [{wanted}]"
        if submit:
            self._press("Enter")
            note += " and pressed Enter"
        self._settle()
        return note + "\n\n" + self.snapshot()

    def press(self, key: str) -> str:
        self._press(key)
        self._settle()
        return f"pressed {key}\n\n" + self.snapshot()

    def scroll(self, pages: float = 1.0) -> str:
        try:
            amount = float(pages)
        except (TypeError, ValueError):
            raise BrowserError(f"pages must be a number, got {pages!r}") from None
        amount = min(max(amount, 0.25), 5.0)
        moved = self.evaluate(
            f"(() => {{ window.scrollBy(0, Math.round(window.innerHeight * 0.85 * {amount}));"
            " return Math.round(window.scrollY || 0); })()"
        )
        time.sleep(0.25)
        return f"scrolled to {moved}px\n\n" + self.snapshot()

    def back(self) -> str:
        self.evaluate("(() => { history.back(); return true; })()")
        time.sleep(0.3)
        self._wait_ready()
        return "went back\n\n" + self.snapshot()

    # -- internals ---------------------------------------------------------- #

    def _press(self, key: str) -> None:
        key = str(key or "").strip()
        if key not in _KEYS:
            raise BrowserError(
                f"unknown key {key!r}; use one of {', '.join(_KEYS)}"
            )
        code, code_name, text = _KEYS[key]
        down = {
            "type": "keyDown", "key": key, "code": code_name,
            "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code,
        }
        up = {
            "type": "keyUp", "key": key, "code": code_name,
            "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code,
        }
        if text:
            down["text"] = text
            down["unmodifiedText"] = text
        self.call("Input.dispatchKeyEvent", down)
        self.call("Input.dispatchKeyEvent", up)

    def _settle(self) -> None:
        """Give a click or a keystroke time to cause (or not cause) a navigation."""
        time.sleep(0.3)
        self._wait_ready(timeout=min(self.timeout, 15.0))

    def _wait_ready(self, timeout: float | None = None) -> bool:
        """Poll `document.readyState` until complete. False means still loading."""
        budget = min(self.timeout, 15.0) if timeout is None else timeout
        deadline = time.monotonic() + budget
        while True:
            try:
                state = self.evaluate("document.readyState", timeout=5.0)
                if state == "complete":
                    time.sleep(0.2)  # let a first paint/fetch hook run
                    return True
            except BrowserError as exc:
                # The old document is going away mid-navigation; a new one is
                # coming. Keep polling until the deadline.
                if "context" not in str(exc).lower() and "destroyed" not in str(exc).lower():
                    raise
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)


def normalize_url(raw: str) -> str:
    """Accept `example.com` as a convenience; refuse anything but http(s)."""
    text = str(raw or "").strip()
    if not text:
        raise BrowserError("url is empty")
    if "://" not in text:
        text = "https://" + text
    scheme = urlsplit(text).scheme.lower()
    if scheme not in {"http", "https"}:
        raise BrowserError(
            f"only http and https pages can be opened, not {scheme or 'that'}"
        )
    return text


def _element_id(value) -> int:
    if isinstance(value, bool):
        raise BrowserError("element id must be the number from a snapshot")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise BrowserError(
            f"element id must be the number from a snapshot, got {value!r}"
        ) from None
    if not 0 <= number <= 79:
        raise BrowserError(f"element id {number} is out of range; take a new snapshot")
    return number
