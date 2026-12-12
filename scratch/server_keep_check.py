"""Check the running code keeps the user's message when a turn hits the step limit.

Starts a throwaway server (separate runtime dir, workspace, port), takes the
operator lease with the bearer token, sends one tool-heavy prompt, then reads
the transcript back over HTTP.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = 8899
BASE = f"http://127.0.0.1:{PORT}"


def request(path: str, token: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data,
        headers={"Content-Type": "application/json",
                 "Authorization": f"Bearer {token}"},
        method="POST" if body is not None else "GET",
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        raw = r.read().decode()
        return json.loads(raw) if raw else {}


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="keepcheck-"))
    runtime = tmp / "runtime"
    ws = tmp / "workspace"
    runtime.mkdir()
    ws.mkdir()
    (ws / "notes.txt").write_text("hello\n" * 20, encoding="utf-8")
    log = open(tmp / "server.log", "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "miniagent.server", "--port", str(PORT),
         "--host", "127.0.0.1", "--runtime-dir", str(runtime),
         "--workspace", str(ws), "--no-stream", "--max-steps", "12"],
        cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
    )
    try:
        info_path = runtime / "server.json"
        for _ in range(120):
            if info_path.exists():
                break
            time.sleep(0.5)
        else:
            print("FAIL: server did not start")
            return 1
        token = json.loads(info_path.read_text())["token"]

        lease = request("/takeover", token,
                        {"client": "keepcheck", "host": "localhost"})["lease"]

        prompt = (
            "Follow these rules exactly. You must run one Python snippet per "
            "step and wait for its result before the next step. Start at n=1 "
            "and call run_python with exactly this code: print('step-1'). "
            "Each reply you send must contain exactly one tool call, never two. "
            "When the result comes back, increase n by 1 and call run_python "
            "with print('step-N') the same way. Do not use a loop; each step "
            "is one plain print. Continue until you have run the snippet for "
            "n=15. Then answer: 'All 15 snippets ran.'"
        )
        status = request("/turn", token, {"lease": lease, "text": prompt})
        print("turn accepted:", status)

        deadline = time.time() + 400
        msgs = []
        while time.time() < deadline:
            time.sleep(3)
            tr = request("/transcript", token)
            msgs = tr.get("messages") or []
            last = str(msgs[-1].get("content", "")) if msgs else ""
            st = request("/status", token)
            if not st.get("busy") and "step" in last.lower() and "limit" in last.lower():
                break
            if not st.get("busy") and not st.get("compacting") and len(msgs) > 3:
                break

        user_msgs = [m for m in msgs if m.get("role") == "user"]
        kept_user = any(prompt[:40] in str(m.get("content", "")) for m in user_msgs)
        tool_msgs = [m for m in msgs if m.get("role") in {"tool", "tool_result"}]
        last = str(msgs[-1].get("content", "")) if msgs else ""
        print("messages:", len(msgs), "user messages:", len(user_msgs),
              "tool results:", len(tool_msgs))
        print("user message kept:", kept_user)
        print("notice last:", "step" in last.lower() and "limit" in last.lower())
        print("last message starts:", last[:140].replace("\n", " "))
        print("PASS" if kept_user else "FAIL")
        return 0 if kept_user else 1
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
