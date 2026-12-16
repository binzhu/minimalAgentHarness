"""The `browser-use` package, behind the same summary-only contract.

This adapter is deliberately thin. browser-use 1.0 brings its own agent loop,
prompt, browser lifecycle and tools; our job is to point it at the same local
browser and model the custom engine uses, keep the output to one short
summary, and throw the transcript away.

Two defaults differ from browser-use's:

* `use_vision`/`judge` are off. The custom engine is text-only, and 1.0 only
  runs its judge when vision is on, so this keeps the engines comparable and
  avoids a screenshot plus an extra model request.
* Telemetry is forced off before the package is imported. There is no reason
  for a local browsing run to phone home, and no config flag to forget.

The `browser-use` package is optional: it is imported inside the function, so
the custom engine keeps working on a machine where it is not installed.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

from miniagent.agent.clock import now_line
from miniagent.agent.context import compose

from ..config import BrowserConfig
from ..errors import BrowserError
from ..summary import compose_summary

# browser-use 1.0 reads this at telemetry setup time; browser-harness has its
# own opt-out and reads it once per process. Both are set before the import,
# which is the only point where they can still take effect.
_TELEMETRY_ENV = {"ANONYMIZED_TELEMETRY": "false", "BH_TELEMETRY": "0"}


def run_browser_task(
    task: str,
    *,
    provider: Any,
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
    """Browse one task with browser-use and return its summary.

    `provider` supplies the model connection (model name, key, base URL);
    explicit values under `tools.browser.browseruse` win. `system_prompt`
    and `extra_tools` are part of the shared engine signature but unused:
    browser-use has its own prompt and toolset.
    """
    task = str(task or "").strip()
    if not task:
        raise BrowserError("task is empty")
    if tool_names is not None:
        # The package builds its own toolset; a profile list cannot filter it.
        # Refuse rather than pretend the list was honored.
        raise BrowserError(
            "the browseruse engine cannot filter its own tools; set "
            '"tools" to null in agents/browser/agent.json, or use the custom '
            "engine"
        )
    if start_url and not start_url.lower().startswith(("http://", "https://")):
        raise BrowserError("url must start with http:// or https://")

    for key, value in _TELEMETRY_ENV.items():
        os.environ[key] = value
    try:
        from browser_use import Agent, Browser, ChatOpenAI
    except ImportError as exc:  # pragma: no cover - depends on the host
        raise BrowserError(
            "could not import the browser-use package ("
            f"{exc}); run `pip install browser-use` (Python 3.11+), or set "
            '"engine" to "custom" in config/server.json tools.browser'
        ) from exc

    settings = config.browser_use
    model = settings.model or getattr(provider, "model", "")
    api_key = settings.api_key or getattr(provider, "api_key", "")
    base_url = settings.base_url or getattr(provider, "base_url", "")
    if not model:
        raise BrowserError(
            "browser-use needs a model: set tools.browser.browseruse.model in "
            "config/server.json, or use a provider that names one"
        )

    llm = ChatOpenAI(
        model=model,
        # A local OpenAI-compatible server usually ignores the value, but the
        # OpenAI client requires one to be present.
        api_key=api_key or "local",
        base_url=base_url or None,
    )
    browser = Browser(
        "chromium",
        headless=config.headless,
        # None lets browser-use resolve Chrome/Chromium/Edge itself.
        executable_path=chrome_executable,
    )

    prompt = task
    if start_url:
        # browser-use opens URLs itself; a URL in the task is its normal way
        # to start there, and it can decide how to get past an interstitial.
        prompt = f"{task}\n\nStart at this URL: {start_url}"
    live = compose(date=now_line(), user_id=user_id)
    if live:
        prompt = f"{live}\n\n{prompt}"

    # A throwaway workspace: the REPL can write scripts and downloads here,
    # and none of it should outlive the call or litter the agent's workspace.
    scratch = Path(tempfile.mkdtemp(prefix="browseruse-"))
    if on_event:
        on_event("browser", {"phase": "start",
                             "detail": f"browser-use · {model}"})
    try:
        agent = Agent(
            task=prompt,
            llm=llm,
            browser=browser,
            workspace=scratch,
            use_vision=settings.use_vision,
            judge=settings.judge,
        )
        result = agent.run_sync(
            max_steps=settings.max_steps,
            timeout=settings.timeout_seconds,
        )
    except BrowserError:
        raise
    except Exception as exc:
        raise BrowserError(f"browser-use failed: {exc}") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
        if on_event:
            on_event("browser", {"phase": "stop", "detail": "browser-use"})

    if on_transcript is not None:
        # The package owns its trace format; take the message list when it
        # exposes one, so the worklog gets as much as this engine can give.
        messages: list[dict] = []
        collect = getattr(result, "all_messages", None)
        if callable(collect):
            try:
                messages = [message for message in collect() if isinstance(message, dict)]
            except Exception:  # noqa: BLE001 - a worklog must not fail the run
                messages = []
        on_transcript(messages, str(result.status), int(result.steps or 0),
                      result.error)

    if result.status == "error":
        raise BrowserError(f"browser-use failed: {result.error or 'unknown error'}")

    summary = (result.text or "").strip()
    if not summary and result.partial is not None:
        summary = str(result.partial).strip()

    if result.status == "completed":
        footer = f"finished after {result.steps} step(s) using browser-use"
    else:
        footer = (
            f"the browser-use agent stopped ({result.status}) after "
            f"{result.steps} step(s) of its {settings.max_steps}-step budget; "
            "the answer may be incomplete"
        )

    usage = result.usage or {}
    prompt_tokens = int(usage.get("input") or 0)
    completion_tokens = int(usage.get("output") or 0)
    parts = [
        f"{result.steps} model request(s)",
        f"{prompt_tokens + completion_tokens:,} tokens",
    ]
    if result.cost_usd is not None:
        parts.append(f"${result.cost_usd:.4f}")
    context = (
        "\n\nbrowsing context: " + ", ".join(parts) +
        " (browser-use; discarded; not part of this conversation)"
    )
    return compose_summary(footer, summary, context)
