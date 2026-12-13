"""Scratch smoke test: the real server, a temp port, /view/ end to end.

Starts `python3 -m miniagent.server` with a stub provider (no turns are run),
uploads a markdown file through /upload as the operator, then GETs /view/<id>
and /file/<id> with the bearer token. Checks the page renders with the doc id
and filename, and that an unknown id 404s.

Run:  python3 scratch/view_smoke.py
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_PORT = 8901
SERVER_PORT = 8900


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        body = json.dumps({"choices": [{"index": 0, "delta": {"content": "ok"}}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {body}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")

    def log_message(self, *args):
        pass


def wait_for(text: str, path: Path, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and text in path.read_text(errors="replace"):
            return True
        time.sleep(0.1)
    return False


def main() -> int:
    runtime = Path(tempfile.mkdtemp(prefix="view-smoke-"))
    log = runtime / "server.log"
    stub = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), Stub)
    threading = __import__("threading")
    threading.Thread(target=stub.serve_forever, daemon=True).start()

    proc = subprocess.Popen(
        [sys.executable, "-m", "miniagent.server",
         "--host", "127.0.0.1", "--port", str(SERVER_PORT),
         "--runtime-dir", str(runtime),
         "--base-url", f"http://127.0.0.1:{MODEL_PORT}/v1",
         "--api-key", "stub"],
        cwd=ROOT, stdout=open(log, "w"), stderr=subprocess.STDOUT)
    try:
        if not wait_for("ready:", log, 30):
            print("server did not start:\n" + log.read_text(errors="replace"))
            return 1
        base = f"http://127.0.0.1:{SERVER_PORT}"
        info = json.loads((runtime / "server.json").read_text())
        headers = {"Authorization": f"Bearer {info['token']}"}

        def get(path: str):
            request = urllib.request.Request(base + path)
            for key, value in headers.items():
                request.add_header(key, value)
            try:
                with urllib.request.urlopen(request, timeout=15) as response:
                    return response.status, response.read(), response.headers
            except urllib.error.HTTPError as exc:
                return exc.code, exc.read(), exc.headers

        # Upload a markdown file as the operator.
        data = base64.b64encode(b"# Smoke\n\nhello viewer\n").decode()
        request = urllib.request.Request(
            base + "/upload", data=json.dumps(
                {"data": f"data:text/markdown;base64,{data}",
                 "name": "smoke.md"}).encode(),
            headers={**headers, "Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read())
        doc_id = payload["attachment"]["id"]
        print("uploaded:", doc_id, payload["attachment"]["mime"])

        code, body, _hdrs = get(f"/view/{doc_id}")
        assert code == 200, f"/view -> {code}"
        page = body.decode()
        assert "{{" not in page, "leftover token"
        assert 'href="/"' in page, "no brand link"
        assert "smoke.md" in page, "no filename"
        assert doc_id in page, "no doc id"
        # The CSP is script-src 'self': an inline <script> would never run,
        # so every script tag on the page must carry a src.
        assert "<script>" not in page, "inline script without src"
        for match in re.finditer(r"<script\b[^>]*>", page):
            assert "src=" in match.group(0), f"inline script: {match.group(0)}"
        assert '<script src="/view.js"' in page, "view.js not referenced"
        print("/view ok:", len(page), "bytes")

        code, body, hdrs = get("/view.js")
        assert code == 200, f"/view.js -> {code}"
        mime = (hdrs.get("Content-Type") or "").split(";")[0].strip()
        assert mime == "text/javascript", f"/view.js mime -> {mime}"
        assert b"document.currentScript.dataset" in body, "view.js body wrong"
        print("/view.js ok:", mime)

        code, body, _hdrs = get(f"/view/{'0' * 16}")
        assert code == 404, f"unknown /view -> {code}"
        assert json.loads(body).get("error") == "not_found"
        print("/view unknown id -> 404 ok")

        code, body, _hdrs = get(f"/file/{doc_id}")
        assert code == 200, f"/file -> {code}"
        assert body == b"# Smoke\n\nhello viewer\n"
        print("/file ok")

        print("SMOKE PASS")
        return 0
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        stub.shutdown()
        shutil.rmtree(runtime, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())