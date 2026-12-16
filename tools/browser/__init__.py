"""Browser: one tool, one throwaway sub-agent, one engine at a time.

The main agent sees `browser(task, url?)` and a summary it can quote. Two
engines implement that same contract:

* `custom/`     — the dependency-free Chrome DevTools Protocol driver
  (`cdp.py`, `ws.py`, `snapshot.py`) and its sub-agent (`agent.py`);
* `browseruse/` — the third-party `browser-use` package, adapted to return
  the same kind of summary.

The `tools.browser` block in `config/server.json` selects one with
`"engine": "custom" | "browseruse"`. Shared pieces stay at the root:
`config.py` (selection, Chrome discovery, both engines' settings), `errors.py`
(the one failure type), and `summary.py` (the cap and footer that keep page
dumps out of the main transcript).

`run_browser_task()` is the entry point. It raises `BrowserError` for a
failure worth telling the model about, and returns a string for the caller's
transcript — never the page dumps the sub-agent worked through.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Sequence

from miniagent.agent.providers import Provider

from .browseruse.agent import run_browser_task as _run_browser_use
from .config import (
    ENGINE_BROWSER_USE,
    ENGINE_CUSTOM,
    BrowserConfig,
    BrowserConfigError,
    BrowserUseConfig,
    CustomConfig,
    find_chrome,
    load_config,
)
from .custom.agent import run_browser_task as _run_custom
from .custom.cdp import Chrome, Page, normalize_url
from .errors import BrowserError
from .summary import MAX_SUMMARY_CHARS

__all__ = [
    "ENGINE_BROWSER_USE",
    "ENGINE_CUSTOM",
    "MAX_SUMMARY_CHARS",
    "BrowserConfig",
    "BrowserConfigError",
    "BrowserError",
    "BrowserUseConfig",
    "Chrome",
    "CustomConfig",
    "Page",
    "find_chrome",
    "load_config",
    "normalize_url",
    "run_browser_task",
]


def run_browser_task(
    task: str,
    *,
    provider: Provider,
    workspace: Path | str,
    config: BrowserConfig,
    chrome_executable: str | None,
    system_prompt: str,
    start_url: str | None = None,
    extra_tools: Sequence[Any] = (),
    tool_names: Sequence[str] | None = None,
    announce_steps: int | None = None,
    user_id: str | None = None,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
    on_transcript: Callable[[list[dict], str, int, str | None], None] | None = None,
) -> str:
    """Dispatch one browsing task to the configured engine.

    `on_transcript` receives the sub-agent's full message list, stop reason,
    step count and error at the end of the run, so the caller can keep a
    worklog. It is separate from `on_event` (display progress).
    """
    engine = _run_browser_use if config.engine == ENGINE_BROWSER_USE else _run_custom
    return engine(
        task,
        provider=provider,
        workspace=workspace,
        config=config,
        chrome_executable=chrome_executable,
        system_prompt=system_prompt,
        start_url=start_url,
        extra_tools=extra_tools,
        tool_names=tool_names,
        announce_steps=announce_steps,
        user_id=user_id,
        on_event=on_event,
        on_transcript=on_transcript,
    )
