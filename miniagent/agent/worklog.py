"""Per-agent worklogs: the full record of one run, kept out of chat.

A sub-agent's file reads, test output and page snapshots must not enter the
main conversation — that is why only its summary comes back. Throwing the
context away entirely, though, leaves no audit trail when a run goes wrong.
The worklog is where that context goes instead:

    agents/<agent>/worklog/<UTC time>-<suffix>.jsonl

When a run belongs to one user, pass `user` to put it under
`agents/<agent>/worklog/<user>/`.

One file per run, written whole at the end. The first line is a header (agent,
task, outcome, step count, error); every following line is one message exactly
as the sub-agent held it. JSONL so `grep` works on it.

The main chat gets the summary and the path, never these contents.
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..config import AGENTS_DIR

__all__ = ["AGENTS_DIR", "worklog_dir", "write_worklog"]


def worklog_dir(agent: str, user: str | None = None) -> Path:
    """The folder where one agent's runs are recorded, optionally per user."""
    root = AGENTS_DIR / agent / "worklog"
    return root / user if user else root


def write_worklog(
    agent: str,
    *,
    task: str,
    messages: list[dict],
    stop_reason: str,
    steps: int,
    error: str | None = None,
    extra: dict[str, Any] | None = None,
    user: str | None = None,
) -> Path:
    """Write one run's full context and return the file's path.

    Best-effort by contract: the caller decides whether a failed write should
    surface. Files are written whole and renamed, so a crash never leaves a
    half file that looks complete.
    """
    started = time.time()
    stamp = datetime.fromtimestamp(started, timezone.utc)
    name = (stamp.strftime("%Y-%m-%dT%H-%M-%SZ")
            + f"-{time.time_ns() % 1_000_000:06d}.jsonl")
    path = worklog_dir(agent, user) / name

    header: dict[str, Any] = {
        "kind": "worklog",
        "agent": agent,
        "started": stamp.isoformat(timespec="seconds"),
        "task": task,
        "stop_reason": stop_reason,
        "steps": steps,
        "messages": len(messages),
        "error": error,
    }
    if user:
        header["user"] = user
    if extra:
        header.update(extra)

    lines = [json.dumps(header, ensure_ascii=False, default=str)]
    for message in messages:
        if isinstance(message, dict):
            lines.append(json.dumps(message, ensure_ascii=False, default=str))

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.replace(temp, path)
    return path


def display_path(path: Path) -> str:
    """The worklog path relative to the project, for a tool result."""
    try:
        return str(path.relative_to(AGENTS_DIR.parent))
    except ValueError:
        return str(path)
