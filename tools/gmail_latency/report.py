"""Latency report for Gmail triage runs, read from the triager worklogs.

Each `email_triager` worklog file starts with a JSON header that carries
`duration_s` (wall time for that email's triage run) and `steps` (how many
model calls the run took). This script reads only those first lines, so it is
cheap even with many worklogs, and prints count, average, median, p95, max,
and the slowest emails.

Run it alone:

    python3 -m tools.gmail_latency.report --user binzhu --days 7

`latency_report()` is the whole entry point for the agent tool.
"""

from __future__ import annotations

import json
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

__all__ = ["latency_report", "read_worklogs"]

WORKLOG_DIR = (Path(__file__).resolve().parents[2]
               / "agents" / "email_triager" / "worklog")


def _header(path: Path) -> dict[str, Any] | None:
    """The first JSON line of one worklog, or None when it is unreadable."""
    try:
        with path.open(encoding="utf-8") as handle:
            line = handle.readline()
    except OSError:
        return None
    try:
        value = json.loads(line)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _started(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def read_worklogs(user: str | None = None,
                  days: float | None = None,
                  now: datetime | None = None) -> list[dict[str, Any]]:
    """Triage headers that carry `duration_s`, newest first.

    `user` picks one folder under the worklog root; None means every user.
    `days` keeps only headers started within that many days of `now`.
    """
    folders: list[Path] = []
    if user:
        candidate = WORKLOG_DIR / user
        if candidate.is_dir():
            folders.append(candidate)
    elif WORKLOG_DIR.is_dir():
        folders.extend(child for child in sorted(WORKLOG_DIR.iterdir())
                       if child.is_dir())
        folders.append(WORKLOG_DIR)  # headers written without a user folder

    cutoff = None
    if days is not None and days > 0:
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)

    rows: list[dict[str, Any]] = []
    for folder in folders:
        try:
            paths = sorted(folder.glob("*.jsonl"))
        except OSError:
            continue
        for path in paths:
            header = _header(path)
            if not header:
                continue
            duration = header.get("duration_s")
            if not isinstance(duration, (int, float)) or isinstance(duration, bool):
                continue
            started = _started(header.get("started"))
            if cutoff is not None and (started is None or started < cutoff):
                continue
            rows.append({
                "user": header.get("user") or folder.name,
                "message_id": header.get("message_id") or "",
                "started": started,
                "duration_s": float(duration),
                "steps": header.get("steps"),
                "file": path.name,
            })
    rows.sort(key=lambda row: row["started"] or datetime.min.replace(tzinfo=timezone.utc),
              reverse=True)
    return rows


def _percentile(values: list[float], fraction: float) -> float:
    """Nearest-rank percentile: no interpolation, fine for small samples."""
    ordered = sorted(values)
    rank = max(1, int(round(fraction * len(ordered) + 0.4999)))
    return ordered[min(rank, len(ordered)) - 1]


def latency_report(user: str | None = None,
                   days: float | None = None,
                   slowest: int = 5) -> str:
    """A short text report of email triage latency, newest data included."""
    rows = read_worklogs(user=user, days=days)
    scope = user or "all users"
    window = f"last {days:g} day(s)" if days else "all time"
    if not rows:
        return (f"No timed triage worklogs for {scope} ({window}). "
                "Old worklogs before the duration_s field have no timing.")

    values = [row["duration_s"] for row in rows]
    total = sum(values)
    steps = [row["steps"] for row in rows if isinstance(row["steps"], int)]
    lines = [
        f"Gmail triage latency — {scope}, {window}",
        f"runs: {len(rows)} | avg: {statistics.mean(values):.2f}s | "
        f"median: {statistics.median(values):.2f}s | "
        f"p95: {_percentile(values, 0.95):.2f}s | max: {max(values):.2f}s",
    ]
    if steps:
        multi = sum(1 for count in steps if count > 1)
        lines.append(f"steps: avg {statistics.mean(steps):.1f} | "
                     f"{multi}/{len(steps)} runs took more than one model call")
    limit = max(1, min(int(slowest or 5), 20))
    lines.append(f"slowest {min(limit, len(rows))}:")
    for row in sorted(rows, key=lambda item: item["duration_s"], reverse=True)[:limit]:
        when = (row["started"].strftime("%Y-%m-%d %H:%M UTC")
                if row["started"] else "unknown time")
        step_text = f", {row['steps']} step(s)" if row["steps"] is not None else ""
        lines.append(f"- {row['duration_s']:.2f}s — {row['message_id']} "
                     f"({row['user']}, {when}{step_text})")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Report Gmail triage model latency from worklogs.")
    parser.add_argument("--user", help="user id, for example binzhu; default all")
    parser.add_argument("--days", type=float,
                        help="only runs from the last N days; default all")
    parser.add_argument("--slowest", type=int, default=5,
                        help="how many slowest emails to list (default 5)")
    args = parser.parse_args(argv)
    print(latency_report(user=args.user, days=args.days, slowest=args.slowest))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
