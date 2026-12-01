"""Turning flags into a runnable agent — once, for both front doors.

`main.py` (the CLI) and `server.py` (the HTTP transport) ask the same question:
given a prompt file, a tool file, a workspace and a provider, what is the agent
and what should the banner say? That logic used to exist twice and drift once.

Everything provider-specific that is not the drift — default model, default
base URL, where the API key comes from — also lives here, so adding a provider
is a branch in `_connect`, not a branch in two entry points.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .config import (
    DEFAULT_PROMPT_PATH,
    DEFAULT_TOOLS_PATH,
    ConfigError,
    load_text,
)
from .harness import Agent
from .providers import OpenAICompatibleProvider
from .tools import build_toolbox

# Ollama serves an OpenAI-compatible API under /v1. Model capabilities are
# reported by `GET /api/tags`; gemma4:12b lists "tools", which this harness needs.
OLLAMA_BASE_URL = os.environ.get("MINIAGENT_BASE_URL", "http://10.20.30.99:11434/v1")
OLLAMA_MODEL = os.environ.get("MINIAGENT_MODEL", "gemma4:12b")

OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENAI_MODEL = "gpt-4o-mini"


@dataclass(frozen=True)
class BuiltAgent:
    """The agent plus the resolved values a banner or a runtime file needs."""

    agent: Agent
    provider: str
    model: str
    base_url: str
    prompt_path: Path
    tools_path: Path


def build_agent(
    *,
    provider: str = "ollama",
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_steps: int = 12,
    workspace: str | Path = ".",
    system_prompt: str | Path | None = None,
    tools: str | Path | None = None,
    stream: bool = True,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> BuiltAgent:
    """Load config, pick a provider and assemble the agent.

    Configuration is read from files, and failing to find it is an error —
    never a silent fall back to a built-in default.
    """
    prompt_path = Path(system_prompt) if system_prompt else DEFAULT_PROMPT_PATH
    tools_path = Path(tools) if tools else DEFAULT_TOOLS_PATH
    prompt_text = load_text(prompt_path)
    toolbox = build_toolbox(Path(workspace), tools_path)

    base_url, model, api_key = _connect(provider, model, base_url, api_key)

    agent = Agent(
        provider=OpenAICompatibleProvider(
            model=model, api_key=api_key, base_url=base_url, stream=stream
        ),
        toolbox=toolbox,
        system_prompt=prompt_text,
        max_steps=max_steps,
        on_event=on_event,
    )
    return BuiltAgent(
        agent=agent,
        provider=provider,
        model=model,
        base_url=base_url,
        prompt_path=prompt_path,
        tools_path=tools_path,
    )


def _connect(provider: str, model: str | None, base_url: str | None,
             api_key: str | None) -> tuple[str, str, str | None]:
    """Provider defaults, in one place. Adding one starts here."""
    if provider == "ollama":
        # Ollama ignores the key, but the Authorization header must be present.
        return (base_url or OLLAMA_BASE_URL, model or OLLAMA_MODEL,
                api_key or "ollama")
    if provider == "openai":
        if not api_key:
            raise ConfigError("no API key: set OPENAI_API_KEY or pass --api-key")
        return base_url or OPENAI_BASE_URL, model or OPENAI_MODEL, api_key
    raise ConfigError(f"unknown provider {provider!r}; use ollama or openai")
