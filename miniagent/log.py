"""Timestamped one-line log output, for `server.log`.

The server's stdout is a file, so a line with no time cannot be matched to a
request or to the `--verbose` report of what the server was doing. Everything
written through here starts with the local date and time.

`verbose` lines are written only when the server was started with `--verbose`.
They add detail that costs a line but not a decision: the exact numbers behind
a compaction, and why it did or did not run.
"""

from __future__ import annotations

from datetime import datetime

# Set once, at startup, from the server's `--verbose` flag.
_verbose = False


def set_verbose(flag: bool) -> None:
    """Turn the detailed lines on or off. Called once by the server."""
    global _verbose
    _verbose = bool(flag)


def verbose_enabled() -> bool:
    return _verbose


def stamp() -> str:
    """The prefix every line carries: local date and time, to the second."""
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(message: str, verbose: bool = False) -> None:
    """Write one line to the log, with a timestamp.

    `verbose=True` drops the line unless the server runs with `--verbose`.
    Flushed at once: a crash must not take the lines that explain it with it.
    """
    if verbose and not _verbose:
        return
    print(f"{stamp()} {message}", flush=True)
