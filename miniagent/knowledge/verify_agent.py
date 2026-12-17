"""Tool-using verification agent for one saved knowledge entry.

`verify.py` compares an entry with newer user messages in one model call. When
verification may do more, this module runs a small bounded Agent loop with
extra evidence tools:

- `web_search` for external facts that may have changed (versions, prices,
  documentation, public information), when web search is configured;
- `list_dir`, `read_file`, `run_python`, `run_terminal_command` for entries
  about this assistant itself (its tools, code or known limitations), so a
  fixed bug can be checked against the workspace and its tests.

The agent never gets `write_file` or sub-agent tools: a check may inspect and
run tests, but it must not change the project. It returns the final reply
text; `verify.py` still parses the JSON verdict and updates the store.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..agent.agents import load_agent
from ..agent.clock import now_line
from ..agent.context import compose
from ..agent.harness import Agent
from ..agent.tools import Toolbox, build_toolbox
from ..config import ToolsSettings
from .extract import complete_locked

AGENT_NAME = "knowledge_qa"
WEB_TOOL = "web_search"
CHECK_TOOLS = ("list_dir", "read_file", "run_python", "run_terminal_command")


def build_verify_toolbox(
    workspace: str | Path | None,
    tool_settings: ToolsSettings | None = None,
    *,
    web: bool = True,
    checks: bool = True,
) -> Toolbox | None:
    """The verifier's tools, or None when no evidence tool is enabled."""
    if workspace is None:
        return None
    wanted: list[str] = []
    if web:
        wanted.append(WEB_TOOL)
    if checks:
        wanted.extend(CHECK_TOOLS)
    if not wanted:
        return None
    box = build_toolbox(
        Path(workspace),
        agent_tools=frozenset(wanted),
        tool_settings=tool_settings or ToolsSettings(),
    )
    return box if box.names else None


def instruction_for(toolbox: Toolbox | None) -> str:
    """The knowledge_qa policy plus the tools present on this toolbox."""
    has_web = toolbox is not None and toolbox.get(WEB_TOOL) is not None
    has_checks = toolbox is not None and any(
        toolbox.get(name) is not None for name in CHECK_TOOLS)
    lines = [load_agent(AGENT_NAME).prompt().strip(), "",
             "Available evidence tools for this check:"]
    if has_web:
        lines.append("- web_search is available for external facts.")
    else:
        lines.append(
            "- web_search is not available; return no_evidence for external "
            "facts instead of guessing.")
    if has_checks:
        lines.append(
            "- Workspace checks are available: list_dir, read_file, run_python, "
            "run_terminal_command. Inspect code and tests, then run a targeted "
            "check. Never edit files or run destructive commands.")
    else:
        lines.append(
            "- Workspace checks are not available; return no_evidence for "
            "entries about this assistant's own behavior.")
    return "\n".join(lines)


class _SerializedProvider:
    """Hold the background model lock around each call of the agent loop."""

    def __init__(self, provider: Any) -> None:
        self._provider = provider

    def __getattr__(self, name: str) -> Any:
        return getattr(self._provider, name)

    def complete(self, *args: Any, **kwargs: Any) -> Any:
        return complete_locked(self._provider, *args, **kwargs)


def verify_text(provider: Any, entry: dict, evidence: str, *,
                toolbox: Toolbox, max_steps: int = 6) -> str:
    """Run one bounded tool-using verification; return the final reply text."""
    budget = max(1, int(max_steps))
    agent = Agent(
        provider=_SerializedProvider(provider),
        toolbox=toolbox,
        system_prompt=instruction_for(toolbox),
        max_steps=budget,
        live_context=lambda: compose(
            date=now_line(), max_steps=budget, scope="this check"),
        log_tag="verify",
    )
    result = agent.run(_entry_prompt(entry, evidence))
    if result.stop_reason != "final_answer":
        if result.stop_reason == "provider_error":
            raise RuntimeError(result.error or "provider error")
        return ""
    return result.text or ""


def _entry_prompt(entry: dict, evidence: str) -> str:
    return (
        "Saved entry:\n"
        f"[{entry.get('id')}] kind={entry.get('kind')} "
        f"topic={entry.get('topic')} key={entry.get('key')} "
        f"as_of={entry.get('as_of')} updated={entry.get('updated')} "
        f"source={entry.get('source')}\n"
        f"text: {entry.get('text')}\n\n"
        "Newer user messages (oldest first, may be empty):\n"
        f"{evidence or '(none)'}"
    )


__all__ = ["AGENT_NAME", "CHECK_TOOLS", "WEB_TOOL", "build_verify_toolbox",
           "instruction_for", "verify_text"]
