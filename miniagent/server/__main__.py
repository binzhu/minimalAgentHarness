"""Keep `python -m miniagent.server` working after the move into a package."""

from __future__ import annotations

from .server import main

if __name__ == "__main__":
    raise SystemExit(main())
