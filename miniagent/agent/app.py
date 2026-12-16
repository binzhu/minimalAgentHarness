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

from .agents import load_agent
from .clock import now_line
from ..config import (
    DEFAULT_TOOLS_PATH,
    KNOWN_PROVIDERS,
    ConfigError,
    ServerConfig,
    load_server_config,
    load_text,
)
from .context import compose
from .harness import DEFAULT_MAX_STEPS, Agent
from .providers import OpenAICompatibleProvider
from .tools import build_toolbox

# Ollama serves an OpenAI-compatible API under /v1. Model capabilities are
# reported by `GET /api/tags`; gemma4:12b lists "tools", which this harness needs.
# These are generic fallbacks only: a LAN endpoint or a different model belongs
# in the gitignored config/server.json (or MINIAGENT_BASE_URL / MINIAGENT_MODEL).
OLLAMA_BASE_URL = "http://localhost:11434/v1"
OLLAMA_MODEL = "gemma4:12b"

OPENAI_BASE_URL = "https://api.openai.com/v1"
OPENAI_MODEL = "gpt-4o-mini"

# Strata serves the OpenAI-compatible API and its own web app on one port, and
# `GET /v1/models` names the model it has loaded. Like the others this is only a
# generic fallback: the LAN address and model belong in config/server.json.
STRATA_BASE_URL = "http://localhost:8080/v1"
STRATA_MODEL = "qwen4-35b-a3b-balanced"

# OpenCode Console's OpenAI-compatible gateway. Pay-as-you-go and Go use
# different roots: `.../inference` and `.../inference/go`. Free-tier models are
# only served to the OpenCode client, so an API key here needs a paid or Go
# workspace. Any model id from Console works; this is just a cheap default.
OPENCODE_BASE_URL = "https://opencode.ai/inference/openai/v1"
OPENCODE_MODEL = "deepseek-v4.1-flash"


@dataclass(frozen=True)
class BuiltAgent:
    """The agent plus the resolved values a banner or a runtime file needs."""

    agent: Agent
    provider: str
    model: str
    base_url: str
    prompt_path: Path
    tools_path: Path
    allowed_tools: frozenset[str] | None
    inject_knowledge: bool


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
    agent: str = "franky",
    stream: bool = True,
    on_event: Callable[[str, dict[str, Any]], None] | None = None,
) -> BuiltAgent:
    """Load config, pick a provider and assemble the agent.

    `agent` names a profile under `agents/` (prompt, budget, tools). The
    `system_prompt` and `max_steps` arguments still override that profile, for
    the CLI's flags; the profile is what fills in the rest.
    Configuration is read from files, and failing to find it is an error —
    never a silent fall back to a built-in default.
    """
    profile = load_agent(agent)
    prompt_path = Path(system_prompt) if system_prompt else profile.prompt_path
    tools_path = Path(tools) if tools else DEFAULT_TOOLS_PATH
    prompt_text = load_text(prompt_path)

    config = load_server_config()
    budget = max_steps if max_steps is not None else profile.max_steps
    # The budget is announced as live context, not pasted into the prompt:
    # it sits at the end of each request and never enters the transcript.
    def live_context() -> str | None:
        return compose(date=now_line(), max_steps=budget, scope="this turn")

    provider = provider or config.main_provider or "ollama"
    base_url, model, api_key = _connect(provider, model, base_url, api_key, config)

    def subagent_provider() -> OpenAICompatibleProvider:
        """A fresh connection for a tool that runs its own agent (browser).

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
        agent_tools=profile.tools,
        browser_agent=load_agent("browser"),
        coding_agent=load_agent("coding_agent"),
        tool_settings=config.tools,
    )

    runtime = Agent(
        provider=OpenAICompatibleProvider(
            model=model, api_key=api_key, base_url=base_url, stream=stream
        ),
        toolbox=toolbox,
        system_prompt=prompt_text,
        max_steps=budget if budget is not None else DEFAULT_MAX_STEPS,
        live_context=live_context,
        on_event=on_event,
    )
    return BuiltAgent(
        agent=runtime,
        provider=provider,
        model=model,
        base_url=base_url,
        prompt_path=prompt_path,
        tools_path=tools_path,
        allowed_tools=profile.tools,
        inject_knowledge=profile.inject_knowledge,
    )


def subagent_provider_factory(
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> Callable[[], OpenAICompatibleProvider]:
    """A factory that builds a fresh, non-streaming provider per call.

    Background sub-agents (email triage) have no page watching their deltas,
    and each run gets its own provider so transport state is never shared.
    The provider settings are resolved the same way `build_agent` resolves
    them.
    """
    config = load_server_config()
    chosen = provider or config.main_provider or "ollama"
    resolved_base, resolved_model, resolved_key = _connect(
        chosen, model, base_url, api_key, config)

    def make() -> OpenAICompatibleProvider:
        return OpenAICompatibleProvider(
            model=resolved_model, api_key=resolved_key,
            base_url=resolved_base, stream=False)

    return make


def extract_provider_factory(
    config: ServerConfig | None = None, *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
) -> Callable[[], OpenAICompatibleProvider]:
    """A factory for the model that runs knowledge extraction.

    `knowledge.extract` in config/server.json wins when any of its fields is
    set; unset fields come from the provider block it names. With no extract
    block, the main provider is used with the same explicit overrides as the
    chat (the server's CLI flags pass theirs here).
    """
    config = config or load_server_config()
    extract = config.knowledge.extract
    main_provider = provider or config.main_provider or "ollama"
    if extract.configured:
        chosen = extract.provider or main_provider
        block = config.provider_settings(chosen)
        resolved_base, resolved_model, resolved_key = _connect(
            chosen,
            extract.model or block.model,
            extract.base_url or block.base_url,
            extract.api_key or block.api_key,
            config,
        )
    else:
        resolved_base, resolved_model, resolved_key = _connect(
            main_provider, model, base_url, api_key, config)

    def make() -> OpenAICompatibleProvider:
        return OpenAICompatibleProvider(
            model=resolved_model, api_key=resolved_key,
            base_url=resolved_base, stream=False)

    return make


def _connect(provider: str, model: str | None, base_url: str | None,
             api_key: str | None,
             config: ServerConfig) -> tuple[str, str, str | None]:
    """Provider defaults, in one place. Adding one starts here.

    Precedence is explicit argument, then environment, then `config/server.json`,
    then the generic fallback. That is the same ordering every entry point uses
    for its own defaults.
    """
    settings = config.provider_settings(provider) if provider in KNOWN_PROVIDERS \
        else None
    if settings is None:
        raise ConfigError(
            f"unknown provider {provider!r}; use {', '.join(KNOWN_PROVIDERS)}")
    resolved_base = (base_url or os.environ.get("MINIAGENT_BASE_URL")
                     or settings.base_url)
    resolved_model = (model or os.environ.get("MINIAGENT_MODEL")
                      or settings.model)
    # A key given for this run or this machine wins over the selected block's
    # own key, the way every other setting is resolved.
    resolved_key = (api_key or os.environ.get("MINIAGENT_API_KEY")
                    or settings.api_key)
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
    if provider == "opencode":
        resolved_key = resolved_key or os.environ.get("OPENCODE_API_KEY")
        if not resolved_key:
            raise ConfigError(
                "no API key: set OPENCODE_API_KEY, put provider.opencode.api_key "
                "in config/server.json, or pass --api-key")
        return (resolved_base or OPENCODE_BASE_URL,
                resolved_model or OPENCODE_MODEL, resolved_key)
    raise ConfigError("internal: no branch for provider " + repr(provider))
