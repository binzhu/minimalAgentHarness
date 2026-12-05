"""The one browser failure the caller needs to know about.

Both engines raise this, so `browseruse.run_browser_task()` has a single
failure type whether it drove Chrome itself or handed the task to the
`browser-use` package. The tool wrapper turns it into a `ToolError`, which is
what the model gets to read and react to.
"""

from __future__ import annotations


class BrowserError(RuntimeError):
    """The browser could not launch, died, or refused an operation."""
