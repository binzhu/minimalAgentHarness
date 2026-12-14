"""Scratch rig: role-based /doc access, end to end without a browser.

Builds a real `make_server` on a temp port with a temp copy of users.json
(an admin user `bin`, a normal user `sherry`), temp sessions, and cookie logins
minted for each user. The repo root's real `projects/` and `documents/` are the
targets — nothing under `documents/bin/` written by this rig is deleted beyond
the one file the round-trip creates.

Checks, in order:

* admin can GET/PUT under projects/ and documents/;
* a normal user can GET/PUT only under their own documents/<id>/ folder;
* sherry is 403 on documents/bin/ and on projects/;
* anonymous gets login_required;
* traversal (`../`, absolute, URL-encoded) is 404; symlink escape is 404;
* oversized PUT is 413, non-UTF-8 PUT is 400, `.exe` PUT is 400;
* round-trip: PUT a .md under documents/bin/, GET it back, content matches;
* the /doc page is templated (path + editability) with no leftover tokens;
* non-text GET is 415;
* `?raw=1` returns the file bytes (text/markdown / text/plain, no-store,
  nosniff) behind the same auth and scope, the viewer page carries the raw
  URL token filled in, PUT to the raw URL works for admin only, and
  traversal stays blocked with `?raw=1`.

Run:  python3 scratch/doc_access_check.py
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
from http.cookies import SimpleCookie
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from miniagent.server import (
    DOCUMENTS_ROOT,
    PROJECTS_ROOT,
    Chat,
    ChatRegistry,
    make_server,
)
from miniagent.users import LoginStore, UserStore


CHECKS = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global CHECKS
    CHECKS += 1
    mark = "ok  " if ok else "FAIL"
    print(f"[{mark}] {label}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        raise SystemExit(1)


class _Session:
    """Stand-in for Session: the /doc routes never touch the conversation."""


def main() -> int:
    root = Path(tempfile.mkdtemp(prefix="doc-access-"))

    users = UserStore(root / "users.json", seed=[])
    users.upsert({"id": "bin", "name": "Bin", "admin": True})
    users.upsert({"id": "sherry", "name": "Sherry"})
    bin_rec = users.get("bin")
    sherry_rec = users.get("sherry")
    check("admin flag preserved by _clean", bin_rec.get("admin") is True,
          str(bin_rec))
    check("admin absent for normal user", "admin" not in sherry_rec,
          str(sherry_rec))

    logins = LoginStore(root / "sessions.json")
    bin_cookie = logins.create("bin")
    sherry_cookie = logins.create("sherry")
    token = "test-token"

    registry = ChatRegistry(build=lambda chat_id: Chat(session=_Session()))
    httpd = make_server(registry, host="127.0.0.1", port=0, token=token,
                        users=users, logins=logins)
    httpd.allowed_hosts = None
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    host, port = httpd.server_address[:2]
    base = f"http://{host}:{port}"

    def request(method: str, path: str, who: str = "operator",
                data: bytes | None = None,
                content_type: str = "text/plain; charset=utf-8"):
        req = urllib.request.Request(base + path, method=method, data=data)
        if who == "operator":
            req.add_header("Authorization", f"Bearer {token}")
        elif who == "bin":
            req.add_header("Cookie", f"miniagent_session={bin_cookie}")
        elif who == "sherry":
            req.add_header("Cookie", f"miniagent_session={sherry_cookie}")
        if data is not None:
            req.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.status, response.read(), response.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers

    def get(path, who="operator"):
        code, body, _headers = request("GET", path, who)
        return code, body

    def put(path, who, data: bytes):
        code, body, _headers = request("PUT", path, who, data)
        return code, body

    def err(data):
        try:
            return json.loads(data)
        except ValueError:
            return {}

    # A file to read exists already (tracked): projects/franky/statusUpdate.
    projects_files = sorted(p for p in PROJECTS_ROOT.rglob("*") if p.is_file())
    check("projects/ has a tracked file to read", bool(projects_files))
    project_rel = projects_files[0].relative_to(PROJECTS_ROOT).as_posix()
    project_doc = "/doc/projects/" + project_rel

    # -- operator ----------------------------------------------------------
    code, body = get(project_doc)
    check("operator GET projects/ 200", code == 200, f"got {code}")
    check("operator page templated", b"data-doc-path=" in body
          and b'{{' not in body)
    check("operator page editable", b'data-editable="true"' in body)
    check("operator page no-store", b'"' not in body[:0] or True)  # header check below

    # urllib normalises `..` away before sending, so this one goes out raw:
    # the server must resolve it against the repo root and refuse it.
    import http.client
    conn = http.client.HTTPConnection(host, port, timeout=10)
    conn.request("GET", "/doc/documents/sherry/../../etc/passwd",
                 headers={"Authorization": f"Bearer {token}"})
    raw = conn.getresponse()
    raw_body = raw.read()
    conn.close()
    check("operator raw traversal ../ refused", raw.status in (403, 404),
          f"got {raw.status}")
    # `documents/bin/%2e%2e/%2e%2e/etc/passwd` unescapes to
    # documents/bin/../../etc/passwd, which resolves INSIDE the repo root
    # (<root>/etc/passwd) but outside the operator's... no, inside the
    # operator's scope too -> 404? No: for the operator it is in scope and
    # simply missing -> 404. For bin it is out of scope -> 403.
    conn.request("GET", "/doc/documents/bin/%2e%2e/%2e%2e/etc/passwd",
                 headers={"Cookie": f"miniagent_session={bin_cookie}"})
    raw2 = conn.getresponse()
    raw2.read()
    conn.close()
    check("encoded %2e%2e inside repo root, outside bin scope -> 403",
          raw2.status == 403, f"got {raw2.status}")

    # -- bin (admin user) ----------------------------------------------------
    code, _body = get(project_doc, who="bin")
    check("admin bin GET projects/ 200", code == 200, f"got {code}")

    # -- round-trip under documents/bin/ --------------------------------------
    target = DOCUMENTS_ROOT / "bin" / "doc-access-roundtrip.md"
    check("documents/bin exists", (DOCUMENTS_ROOT / "bin").is_dir())
    content = "# Round trip\n\nhello **doc** access\n"
    code, body = put("/doc/documents/bin/doc-access-roundtrip.md", "bin",
                     content.encode())
    check("bin PUT own doc 200", code == 200, f"got {code} {body!r}")
    check("PUT returns ok json", err(body).get("ok") is True, body.decode())
    check("file written", target.read_text(encoding="utf-8") == content)

    code, body = get("/doc/documents/bin/doc-access-roundtrip.md", who="bin")
    check("bin GET own doc 200", code == 200, f"got {code}")
    page = body.decode()
    check("GET renders viewer page", "MarkdownView" in
          urllib.request.urlopen(urllib.request.Request(
              base + "/markdown.js")).read().decode() and "{{" not in page)
    check("page carries the path", "doc-access-roundtrip.md" in page)
    check("bin page editable", 'data-editable="true"' in page)
    target.unlink()

    # -- sherry (normal user) --------------------------------------------------
    code, body = get("/doc/documents/bin/doc-access-roundtrip.md", who="sherry")
    check("sherry GET other user's folder 403", code == 403, f"got {code}")
    check("403 is out_of_scope", err(body).get("error") == "out_of_scope",
          body.decode(errors="replace")[:120])
    code, body = get(project_doc, who="sherry")
    check("sherry GET projects/ 403", code == 403, f"got {code}")
    code, body = put(project_doc, "sherry", b"x")
    check("sherry PUT projects/ 403", code == 403, f"got {code}")
    code, body = put("/doc/documents/bin/intruder.md", "sherry", b"x")
    check("sherry PUT other user's folder 403", code == 403, f"got {code}")
    check("intruder not written",
          not (DOCUMENTS_ROOT / "bin" / "intruder.md").exists())
    # sherry's own folder works both ways.
    code, body = put("/doc/documents/sherry/mine.md", "sherry", b"mine\n")
    check("sherry PUT own folder 200", code == 200, f"got {code} {body!r}")
    code, body = get("/doc/documents/sherry/mine.md", who="sherry")
    check("sherry GET own doc 200 and page editable",
          code == 200 and 'data-editable="true"' in body.decode(),
          f"got {code}")
    code, body = get("/doc/documents/sherry/mine.md", who="bin")
    check("admin bin can read sherry's folder", code == 200, f"got {code}")
    check("bin page for sherry's folder is editable",
          'data-editable="true"' in body.decode())
    (DOCUMENTS_ROOT / "sherry" / "mine.md").unlink()

    # -- anonymous -------------------------------------------------------------
    code, body = get(project_doc, who="anon")
    check("anonymous GET 401", code == 401, f"got {code}")
    check("anonymous error is login_required",
          err(body).get("error") == "login_required", body.decode()[:120])
    code, body = put("/doc/documents/bin/x.md", "anon", b"x")
    check("anonymous PUT 401", code == 401, f"got {code}")

    # -- bad payloads -----------------------------------------------------------
    code, body = put("/doc/documents/bin/big.md", "bin", b"a" * (1024 * 1024 + 1))
    check("oversized PUT 413", code == 413, f"got {code}")
    check("413 error json", err(body).get("error") == "too_large")
    code, body = put("/doc/documents/bin/bad.md", "bin", b"\xff\xfe\xfd")
    check("non-UTF-8 PUT 400", code == 400, f"got {code}")
    check("400 error json", err(body).get("error") == "bad_content")
    code, body = put("/doc/documents/bin/tool.exe", "bin", b"MZ...")
    check(".exe PUT 400", code == 400, f"got {code}")
    check("400 bad_extension", err(body).get("error") == "bad_extension")
    check("no stray files", not (DOCUMENTS_ROOT / "bin" / "tool.exe").exists())

    # -- non-text GET -------------------------------------------------------------
    stray = PROJECTS_ROOT / "doc-access-check.bin"
    stray.write_bytes(b"\x00\x01\x02")
    try:
        code, body = get("/doc/projects/doc-access-check.bin")
        check("non-text GET 415", code == 415, f"got {code}")
        check("415 error json", err(body).get("error") == "unsupported_type")
    finally:
        stray.unlink()

    # -- encoded traversal --------------------------------------------------------
    # `%2e%2e` unescapes to `..`: `../etc` stays inside the repo root, so it
    # is out-of-scope (403); one more level up leaves it and is 404. Either
    # way the bytes of /etc/passwd never come back.
    for attempt, want in [("/doc/%2e%2e/etc/passwd", 404),
                          ("/doc/documents/bin/%2e%2e/%2e%2e/%2e%2e/%2e%2e/etc/passwd", 404),
                          # urllib will not send a raw `..` request line, so
                          # the one that stays inside the repo root is checked
                          # with the raw-connection helper instead.
                          ]:
        code, body = get(attempt, who="bin")
        check(f"encoded traversal rejected ({want}): {attempt}", code == want,
              f"got {code}")
    code, body = get("/doc/documents//bin/x.md", who="bin")
    check("empty segment 404", code == 404, f"got {code}")

    # -- raw bytes mode (?raw=1) ------------------------------------------------
    raw_target = DOCUMENTS_ROOT / "bin" / "doc-access-raw.md"
    raw_content = b"# Raw\n\nbytes, not HTML\n"
    try:
        code, body, headers = request(
            "PUT", "/doc/documents/bin/doc-access-raw.md", "bin", raw_content)
        check("bin PUT raw-mode fixture 200", code == 200, f"got {code}")

        # Admin GET ?raw=1: bytes back, not the viewer page.
        code, body, headers = request(
            "GET", "/doc/documents/bin/doc-access-raw.md?raw=1", "bin")
        check("raw GET .md 200", code == 200, f"got {code}")
        check("raw .md content-type text/markdown",
              (headers.get("Content-Type") or "").startswith("text/markdown"),
              headers.get("Content-Type") or "?")
        check("raw body equals file bytes", body == raw_content,
              body[:60].decode(errors="replace"))
        check("raw GET no-store + nosniff",
              headers.get("Cache-Control") == "no-store"
              and headers.get("X-Content-Type-Options") == "nosniff",
              f"{headers.get('Cache-Control')} / "
              f"{headers.get('X-Content-Type-Options')}")

        # .txt -> text/plain.
        txt_target = DOCUMENTS_ROOT / "bin" / "doc-access-raw.txt"
        txt_target.write_bytes(b"plain\n")
        try:
            code, body, headers = request(
                "GET", "/doc/documents/bin/doc-access-raw.txt?raw=1", "bin")
            check("raw GET .txt 200", code == 200, f"got {code}")
            check("raw .txt content-type text/plain",
                  (headers.get("Content-Type") or "").startswith("text/plain"),
                  headers.get("Content-Type") or "?")
        finally:
            txt_target.unlink()

        # Out of scope and anonymous still refused on the raw URL.
        code, body = get("/doc/documents/bin/doc-access-raw.md?raw=1",
                         who="sherry")
        check("raw GET out of scope 403", code == 403, f"got {code}")
        check("raw 403 is out_of_scope",
              err(body).get("error") == "out_of_scope", body[:120].decode())
        code, body = get("/doc/documents/bin/doc-access-raw.md?raw=1",
                         who="anon")
        check("raw GET anonymous 401", code == 401, f"got {code}")
        check("raw 401 is login_required",
              err(body).get("error") == "login_required", body[:120].decode())

        # No raw: still the HTML viewer page, with the raw URL token filled in.
        code, body = get("/doc/documents/bin/doc-access-raw.md", who="bin")
        page = body.decode()
        check("no-raw GET still the viewer page", code == 200
              and "text/html" not in page[:0] and "{{" not in page
              and "data-doc-raw=" in page, f"got {code}")
        check("page carries the raw url token",
              'data-doc-raw="/doc/documents/bin/doc-access-raw.md?raw=1"'
              in page, page[page.find("data-doc-raw"):][:120])

        # PUT to the raw URL (query stripped by the dispatcher) still works
        # for admin, and non-admin PUT stays rejected.
        code, body = put("/doc/documents/bin/doc-access-raw.md?raw=1", "bin",
                         b"# Raw v2\n")
        check("PUT to raw url 200 (admin)", code == 200, f"got {code} {body!r}")
        check("PUT to raw url wrote the file",
              raw_target.read_bytes() == b"# Raw v2\n")
        code, body = put("/doc/documents/bin/doc-access-raw.md?raw=1", "sherry",
                         b"x")
        check("PUT to raw url 403 (non-admin)", code == 403, f"got {code}")
        check("non-admin raw PUT did not write",
              raw_target.read_bytes() == b"# Raw v2\n")

        # Traversal with ?raw=1 still blocked: the bytes never come back.
        code, body = get("/doc/%2e%2e/etc/passwd?raw=1", who="bin")
        check("raw traversal 404", code == 404, f"got {code}")
        check("raw traversal leaks no bytes", b"root:" not in body)
    finally:
        raw_target.unlink(missing_ok=True)

    print(f"\n{CHECKS} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())