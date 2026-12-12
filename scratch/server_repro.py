"""Scratch: the real server, a stub model, and a tiny window.

Starts `miniagent.server` with `--context-tokens 1500` in a temp runtime, signs
in as a demo user, sends turns with big questions, and checks that the chat
never shrinks and that compaction is announced. Kills everything at the end.

Run:  python3 scratch/server_repro.py
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODEL_PORT = 8899
SERVER_PORT = 8898


class Stub(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        messages = payload.get("messages") or []
        answer = f"stub answer to {len(messages)} messages"
        body = json.dumps({"choices": [{"index": 0, "delta": {"content": answer}}]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(f"data: {body}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def log_message(self, *args):
        pass


def free(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def wait_for(text: str, path: Path, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if path.exists() and text in path.read_text(errors="replace"):
            return True
        time.sleep(0.1)
    return False


class Client:
    """The operator's door: the bearer token from `server.json`."""

    def __init__(self, base: str, token: str) -> None:
        self.base = base
        self.headers = {"Authorization": f"Bearer {token}"}

    def _open(self, request):
        for key, value in self.headers.items():
            request.add_header(key, value)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read())

    def get(self, path: str):
        return self._open(urllib.request.Request(self.base + path))

    def post(self, path: str, body: dict):
        if getattr(self, "lease", None) and path not in {"/attach", "/takeover"}:
            body = {**body, "lease": self.lease}
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"})
        return self._open(request)

    def attach(self) -> None:
        self.lease = self.post("/attach", {"client": "test", "host": "localhost"})["lease"]


def main() -> int:
    runtime = Path(tempfile.mkdtemp(prefix="server-repro-"))
    log = runtime / "server.log"
    stub = ThreadingHTTPServer(("127.0.0.1", MODEL_PORT), Stub)
    threading.Thread(target=stub.serve_forever, daemon=True).start()

    env = dict(os.environ, MINIAGENT_CONTEXT_TOKENS="1500")
    proc = subprocess.Popen(
        [sys.executable, "-m", "miniagent.server",
         "--host", "127.0.0.1", "--port", str(SERVER_PORT),
         "--runtime-dir", str(runtime),
         "--base-url", f"http://127.0.0.1:{MODEL_PORT}/v1",
         "--api-key", "stub", "--context-tokens", "1500", "--max-steps", "4",
         "--verbose"],
        cwd=ROOT, env=env,
        stdout=open(log, "w"), stderr=subprocess.STDOUT)
    try:
        if not wait_for("ready:", log, 30):
            print("server did not start:\n" + log.read_text(errors="replace"))
            return 1
        base = f"http://127.0.0.1:{SERVER_PORT}"
        info = json.loads((runtime / "server.json").read_text())
        client = Client(base, info["token"])
        client.attach()
        print("operator; transcript ->", len(client.get("/transcript")["messages"]))

        lengths = []
        for turn in range(1, 6):
            client.post("/turn", {"text": f"turn {turn}: " + "q" * 4000})
            deadline = time.time() + 60
            while time.time() < deadline:
                status = client.get("/status")
                if not status.get("busy"):
                    break
                time.sleep(0.1)
            transcript = client.get("/transcript")
            lengths.append(len(transcript["messages"]))
            status = client.get("/status")
            print(f"turn {turn}: transcript {len(transcript['messages'])} "
                  f"| context {status['context'].get('messages')} "
                  f"~{status['context']['tokens']} tok "
                  f"| complete={transcript.get('complete')} "
                  f"| file {len(json.loads((runtime / 'transcripts' / 'default.json')
                                          .read_text())['messages'])}")

        print("shrank:", [b for a, b in zip(lengths, lengths[1:]) if b < a] or "never")
        text = log.read_text(errors="replace")
        print("compaction log lines:")
        # Lines carry a timestamp now, so match the message, not the start.
        for line in text.splitlines():
            if "compacted:" in line or "compaction:" in line:
                print("  " + line)
        for line in text.splitlines():
            if "resumed" in line or "context: alice" in line:
                print("  " + line)
        # One more restart: the record must come back whole.
        before = lengths[-1]
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=30)
        proc = subprocess.Popen(
            [sys.executable, "-m", "miniagent.server",
             "--host", "127.0.0.1", "--port", str(SERVER_PORT),
             "--runtime-dir", str(runtime),
             "--base-url", f"http://127.0.0.1:{MODEL_PORT}/v1",
                          "--api-key", "stub", "--context-tokens", "1500", "--max-steps", "4",
             "--verbose"],
             cwd=ROOT, env=env,
            stdout=open(log, "a"), stderr=subprocess.STDOUT)
        time.sleep(2)
        info = json.loads((runtime / "server.json").read_text())
        client = Client(base, info["token"])
        client.attach()
        after = client.get("/transcript")
        print(f"after restart: transcript {len(after['messages'])} "
              f"(before {before}) | complete={after.get('complete')}")
        resumed = [line for line in log.read_text(errors="replace").splitlines()
                   if line.startswith("resumed")]
        print("  " + (resumed[-1] if resumed else "no resume line"))
        return 0 if not [b for a, b in zip(lengths, lengths[1:]) if b < a] else 2
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        stub.shutdown()
        shutil.rmtree(runtime, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
