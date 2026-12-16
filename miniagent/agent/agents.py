"""Agent profiles: one file that says what an agent is.

Every agent lives in `agents/<name>/` and now has an `agent.json` beside its
prompt. The file answers three questions the harness used to get from three
places:

* **which prompt** — `prompt`, relative to the agent's folder;
* **how many steps** — `max_steps`, or null for no limit to announce;
* **which tools** — `tools`: `"*"` for everything the harness can offer, a
  list of names, or null for "the engine decides" (the browser engines).

A profile is data, not code. Loading it is strict: a missing file, an unknown
key, a bad number or a path that leaves the agent's folder is a `ConfigError`,
never a silent default. That is the same rule the prompt and tool files follow,
and for the same reason: a typo should stop the run, not change its behavior
quietly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import AGENTS_DIR, ConfigError, load_text

_PROFILE_NAME = "agent.json"
_KEYS = ("prompt", "max_steps", "tools", "inject_knowledge")
ALL_TOOLS = "*"


@dataclass(frozen=True)
class AgentConfig:
    """One agent's prompt, step budget and tool set.

    `tools` is `None` when the profile says null: the agent's engine owns its
    tool list (the browser engines do). `max_steps` is `None` when the profile
    has no budget to announce; the loop still stops at its own default.
    """

    name: str
    source: Path
    prompt_path: Path
    max_steps: int | None = None
    tools: frozenset[str] | None = None
    inject_knowledge: bool = False

    def prompt(self) -> str:
        """The system prompt text. Empty or missing is a `ConfigError`."""
        return load_text(self.prompt_path)


def load_agent(name: str, root: str | Path | None = None) -> AgentConfig:
    """Read `agents/<name>/agent.json` and validate every field.

    `root` exists for tests and for a caller that keeps agents elsewhere; the
    normal path is the project's `agents/` folder.
    """
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ConfigError(f"agent name must be one folder name, not {name!r}")
    base = Path(root) if root is not None else AGENTS_DIR
    folder = base / name
    target = folder / _PROFILE_NAME
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"agent profile not found: {target}") from None
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{target} must contain a JSON object")
    unknown = sorted(set(raw) - set(_KEYS))
    if unknown:
        raise ConfigError(
            f"{target}: unknown setting(s): {', '.join(unknown)}. "
            f"Known: {', '.join(_KEYS)}"
        )

    prompt = raw.get("prompt", "system_prompt.md")
    if not isinstance(prompt, str) or not prompt.strip():
        raise ConfigError(f"{target}: prompt must be a file name")
    folder_resolved = folder.resolve()
    prompt_path = (folder / prompt.strip()).resolve()
    if folder_resolved not in prompt_path.parents:
        raise ConfigError(
            f"{target}: prompt must stay inside {folder_resolved}, "
            f"not {prompt_path}"
        )

    max_steps = raw.get("max_steps")
    if max_steps is not None:
        if isinstance(max_steps, bool) or not isinstance(max_steps, int):
            raise ConfigError(f"{target}: max_steps must be an integer or null")
        if not 1 <= max_steps <= 1000:
            raise ConfigError(f"{target}: max_steps must be 1 to 1000")

    tools = raw.get("tools")
    if tools == ALL_TOOLS:
        tools = None
    elif tools is None:
        pass
    elif isinstance(tools, list):
        if not tools or not all(isinstance(item, str) and item.strip()
                                for item in tools):
            raise ConfigError(
                f'{target}: tools must be "*", null, or a non-empty list of names'
            )
        tools = frozenset(item.strip() for item in tools)
    else:
        raise ConfigError(
            f'{target}: tools must be "*", null, or a non-empty list of names'
        )

    inject_knowledge = raw.get("inject_knowledge", False)
    if not isinstance(inject_knowledge, bool):
        raise ConfigError(f"{target}: inject_knowledge must be true or false")

    return AgentConfig(
        name=name,
        source=target,
        prompt_path=prompt_path,
        max_steps=max_steps,
        tools=tools,
        inject_knowledge=inject_knowledge,
    )
