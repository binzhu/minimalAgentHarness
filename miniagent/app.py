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
    KNOWN_PROVIDERS,
    ConfigError,
    LocalConfig,
    load_local_config,
    load_text,
)
from .harness import Agent
from .providers import OpenAICompatibleProvider
from .tools import build_toolbox

# Ollama serves an OpenAI-compatible API under /v1. Model capabilities are
# reported by `GET /api/tags`; gemma4:12b lists "tools", which this harness needs.
# These are generic fallbacks only: a LAN endpoint or a different model belongs
# in the gitignored config/local.json (or MINIAGENT_BASE_URL / MINIAGENT_MODEL).
OLLAMA_BASE_URL = "http://localhost:11434/v1"
OLLAMA_MODEL = "gemma4:12b"

OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENAI_MODEL = "gpt-4o-mini"

# Strata serves the OpenAI-compatible API and its own web app on one port, and
# `GET /v1/models` names the model it has loaded. Like the others this is only a
# generic fallback: the LAN address and model belong in config/local.json.
STRATA_BASE_URL = "http://localhost:8080/v1"
STRATA_MODEL = "qwen4-35b-a3b-balanced"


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
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_steps: int | None = None,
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

    local = load_local_config()
    # The step budget comes from config/local.json unless a flag overrides it.
    # The prompt reads the number through `{{max_steps}}`, so the model is told
    # the room it has instead of guessing.
    if max_steps is None:
        max_steps = local.server.max_steps
    prompt_text = prompt_text.replace("{{max_steps}}", str(max_steps))
    provider = provider or local.main_provider or "ollama"
    base_url, model, api_key = _connect(provider, model, base_url, api_key, local)

    def subagent_provider() -> OpenAICompatibleProvider:
        """A fresh connection for a tool that runs its own agent (browser_use).

        Not streamed: nobody is watching the sub-agent's deltas, and the tool
        returns only its summary. A separate instance per call keeps the
        sub-agent from sharing transport state with the main loop.
        """
        return OpenAICompatibleProvider(
            model=model, api_key=api_key, base_url=base_url, stream=False
        )

    toolbox = build_toolbox(
        Path(workspace), tools_path,
        provider_factory=subagent_provider, on_event=on_event,
        browser_max_steps=local.server.browser_max_steps,
        coding_max_steps=local.server.coding_max_steps,
    )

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
             api_key: str | None,
             local: LocalConfig) -> tuple[str, str, str | None]:
    """Provider defaults, in one place. Adding one starts here.

    Precedence is explicit argument, then environment, then `config/local.json`,
    then the generic fallback. That is the same ordering every entry point uses
    for its own defaults.
    """
    settings = local.provider_settings(provider) if provider in KNOWN_PROVIDERS \
        else None
    if settings is None:
        raise ConfigError(
            f"unknown provider {provider!r}; use {', '.join(KNOWN_PROVIDERS)}")
    resolved_base = (base_url or os.environ.get("MINIAGENT_BASE_URL")
                     or settings.base_url)
    resolved_model = (model or os.environ.get("MINIAGENT_MODEL")
                      or settings.model)
    # A key given for this run or this machine wins over the one in the
    # selected block, the way every other setting is resolved.
    resolved_key = (api_key or os.environ.get("MINIAGENT_API_KEY")
                    or local.api_key or settings.api_key)
    if provider == "ollama":
        # Ollama ignores the key, but the Authorization header must be present.
        return (resolved_base or OLLAMA_BASE_URL,
                resolved_model or OLLAMA_MODEL,
                resolved_key or "ollama")
    if provider == "strata":
        # Strata also ignores the key; it just expects a bearer token.
        return (resolved_base or STRATA_BASE_URL,
                resolved_model or STRATA_MODEL,
                resolved_key or "strata")
    if provider == "openai":
        resolved_key = resolved_key or os.environ.get("OPENAI_API_KEY")
        if not resolved_key:
            raise ConfigError("no API key: set OPENAI_API_KEY or pass --api-key")
        return (resolved_base or OPENAI_BASE_URL,
                resolved_model or OPENAI_MODEL, resolved_key)
    raise ConfigError("internal: no branch for provider " + repr(provider))
