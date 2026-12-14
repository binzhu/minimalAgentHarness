"""Scratch rig: the file viewer feature, end to end without a browser.

Checks, in order:

* the store: a `.md` is accepted as kind `md` with the markdown mime, a
  `.txt` is accepted and served as `text/plain`, PDF bytes are still claimed
  by the pdf format (no regression), binary/NUL bytes are refused, and text
  over the 1 MB cap is refused;
* the server route: a real `ThreadingHTTPServer` on a temp port with a real
  `UploadStore`, signed in as the operator with a bearer token — `/view/<id>`
  answers the templated page, an unknown id answers 404 JSON, and the page
  HTML carries the brand link to `/` and the filename;
* the templating itself: `_ui_text("view.html")` plus the server's token
  replacements produce valid HTML with the doc id filled in.

Run:  python3 scratch/file_viewer_check.py
"""

from __future__ import annotations

import json
import secrets
import sys
import tempfile
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.attachments import UploadStore, find
from miniagent.attachments.protocol import AttachmentError
from miniagent.attachments.store import SUFFIXES
from miniagent.server import (
    APP_NAME,
    Chat,
    ChatRegistry,
    Handler,
    _ui_text,
    make_server,
)
from miniagent.users import UserStore, LoginStore


CHECKS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "ok  " if ok else "FAIL"
    print(f"[{mark}] {label}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(1)


def build_store(root: Path) -> tuple[UploadStore, dict]:
    store = UploadStore(root / "uploads")
    out = {}
    out["md"] = store.save(b"# Hello\n\nSome **markdown**.\n",
                           "text/markdown", "notes.md")
    out["txt"] = store.save(b"just plain text\n", "text/plain", "notes.txt")
    return store, out


def test_store(root: Path) -> None:
    store, saved = build_store(root)

    md, txt = saved["md"], saved["txt"]
    check("md upload accepted", md["kind"] == "document" and md["ext"] == "md",
          str(md))
    check("md mime is text/markdown", md["mime"] == "text/markdown", md["mime"])
    check("txt upload accepted", txt["kind"] == "document", str(txt))
    check("txt served as text/plain", txt["mime"] == "text/plain", txt["mime"])
    check("suffixes include md and txt kinds",
          "md" in SUFFIXES, str(sorted(SUFFIXES)))

    # PDF bytes are still the pdf format's, not text's.
    check("pdf bytes claimed by pdf", find(b"%PDF-1.4\n") is not None
          and find(b"%PDF-1.4\n").kind == "pdf")
    # A real PDF through the store needs poppler; the fake one above is enough
    # for detection. What must not regress: non-UTF-8 binary is refused.
    try:
        store.save(b"\x00\x01\x02\xff\xfe", "application/octet-stream", "bin")
        check("binary refused", False, "accepted")
    except AttachmentError:
        check("binary refused", True)

    # Invalid UTF-8 cannot be stored as text (no format claims it).
    try:
        store.save(b"\xff\xfe\x00bad", "text/plain", "bad.txt")
        check("non-UTF-8 text refused", False, "accepted")
    except AttachmentError:
        check("non-UTF-8 text refused", True)

    # Over the text cap: refused.
    try:
        store.save(b"a" * (1024 * 1024 + 1), "text/plain", "big.txt")
        check("oversize text refused", False, "accepted")
    except AttachmentError:
        check("oversize text refused", True)

    # The bytes come back under the right mime, and the name is retrievable.
    path, mime = store.file(md["id"])
    check("stored md path ends .md", path.suffix == ".md", str(path))
    check("stored md mime", mime == "text/markdown", mime)
    path, mime = store.file(txt["id"])
    check("stored txt mime", mime == "text/plain", mime)
    check("name retrievable", store.name(txt["id"]) == "notes.txt",
          str(store.name(txt["id"])))
    check("unknown id has no name", store.name("0" * 16) is None)


def test_templating(root: Path) -> None:
    page = _ui_text("view.html")
    check("APP_NAME substituted", "{{APP_NAME}}" not in page and APP_NAME in page)
    check("DOC_ID token present before fill", "{{DOC_ID}}" in page)
    check("FILENAME token present before fill", "{{FILENAME}}" in page)
    # The same replacement the route performs.
    doc_id, name = "0123456789abcdef", "notes.md"
    # The same replacement the route performs, including the tokens the
    # path-based /doc viewer added (empty / false in id mode).
    filled = (page.replace("{{DOC_ID}}", doc_id)
                  .replace("{{DOC_PATH}}", "")
                  .replace("{{DOC_RAW_URL}}", "")
                  .replace("{{FILENAME}}", name)
                  .replace("{{EDITABLE}}", "false"))
    check("no tokens left", "{{" not in filled)
    check("doc id filled", f'"{doc_id}"' in filled)
    check("brand link to /", '<a href="/">' in filled)
    check("filename shown", "notes.md" in filled)


class _Session:
    """Stand-in for Session: the viewer route only touches `uploads`."""


def test_route(root: Path) -> None:
    store, saved = build_store(root)
    doc_id = saved["md"]["id"]
    token = "test-token"

    registry = ChatRegistry(build=lambda chat_id: Chat(session=_Session(),
                                                       uploads=store))
    httpd = make_server(registry, host="127.0.0.1", port=0, token=token,
                        users=UserStore(root / "users.json", seed=[]),
                        logins=LoginStore(root / "sessions.json"))
    httpd.allowed_hosts = None
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address[:2]
    base = f"http://{host}:{port}"

    def get(path: str, auth: bool = True):
        request = urllib.request.Request(base + path)
        if auth:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    try:
        # No credentials: the route sits behind the same door as /file.
        code, _headers, body = get(f"/view/{doc_id}", auth=False)
        check("anonymous /view refused", code == 401, f"got {code}")
        payload = json.loads(body)
        check("anonymous error is login_required",
              payload.get("error") == "login_required", str(payload))

        code, headers, body = get(f"/view/{doc_id}")
        check("/view answers 200", code == 200, f"got {code}")
        check("content type html", "text/html" in headers.get("Content-Type", ""),
              headers.get("Content-Type", ""))
        page = body.decode("utf-8")
        check("page has brand link", '<a href="/">' in page)
        check("page shows filename", "notes.md" in page)
        check("page carries doc id", doc_id in page)
        check("page has no leftover tokens", "{{" not in page)
        # The fetch logic lives in the external view.js (the CSP forbids
        # inline scripts), so the page must reference it and view.js must
        # build the /file/<id> route.
        check("page references external view.js", '<script src="/view.js"' in page)
        js_code, _js_headers, js_body = get("/view.js")
        check("/view.js answers 200", js_code == 200, f"got {js_code}")
        check("view.js fetches /file route", b"/file/" in js_body)

        code, _headers, body = get(f"/view/{'0' * 16}")
        check("unknown doc id is 404", code == 404, f"got {code}")
        payload = json.loads(body)
        check("404 is JSON not_found", payload.get("error") == "not_found",
              str(payload))

        # The bytes route still works and serves the right mime.
        code, headers, body = get(f"/file/{doc_id}")
        check("/file still answers 200", code == 200, f"got {code}")
        check("/file mime", headers.get("Content-Type") == "text/markdown",
              headers.get("Content-Type", ""))
        txt_code, txt_headers, _ = get(f"/file/{saved['txt']['id']}")
        check("/file txt mime",
              txt_headers.get("Content-Type") == "text/plain",
              txt_headers.get("Content-Type", ""))
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="file-viewer-"))
    try:
        test_store(root / "store")
        test_templating(root)
        test_route(root / "route")
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)
    print(f"\nall {CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())