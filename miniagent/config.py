"""Configuration: prompts and tool schemas live in files, not in code.

Two things are configuration rather than logic, because they change for reasons
that have nothing to do with the loop:

* the **system prompt** — policy text you tune constantly, and want to diff,
* the **tool schemas** — the JSON the model reads to decide what it can call.

Neither is allowed to fail silently: a missing or malformed file raises
`ConfigError` so a run never quietly uses stale built-in defaults.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Everything is resolved from the project root, so the CLI works from any cwd.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PROMPT_PATH = PROJECT_ROOT / "config" / "system_prompt.md"
# The scheduler's own prompt. Deliberately not the chat one: a job is one
# instruction to carry out, and the household-assistant persona only gets in
# the way of that.
DEFAULT_CRON_PROMPT_PATH = PROJECT_ROOT / "config" / "cron_prompt.md"
DEFAULT_TOOLS_PATH = PROJECT_ROOT / "config" / "tools.json"
# The browsing sub-agent's policy. Like cron_prompt.md this is committed:
# it describes a capability, not one deployment's persona.
DEFAULT_BROWSER_PROMPT_PATH = PROJECT_ROOT / "config" / "browser_prompt.md"
# Local deployment values (LAN address, host names, provider endpoint) live
# outside the repository. `sample.local.json` documents the shape; `local.json`
# is the copy this machine actually uses and is gitignored.
LOCAL_CONFIG_PATH = PROJECT_ROOT / "config" / "local.json"


class ConfigError(RuntimeError):
    """A configuration file is missing, unreadable, or malformed."""


@dataclass(frozen=True)
class ServerSettings:
    """Where this deployment listens, and how browsers reach it."""

    host: str | None = None
    port: int | None = None
    allow_hosts: tuple[str, ...] = ()
    context_tokens: int | None = None


@dataclass(frozen=True)
class ProviderSettings:
    """The model endpoint this deployment talks to."""

    name: str | None = None
    base_url: str | None = None
    model: str | None = None


@dataclass(frozen=True)
class GoogleSettings:
    """The non-secret half of Google sign-in configuration."""

    client_secret: str | None = None
    redirect: str | None = None


@dataclass(frozen=True)
class LocalConfig:
    """Values specific to one machine, loaded from the gitignored local.json.

    Every field is optional: a missing file, or a missing key, means "use the
    generic default". An existing but malformed file raises `ConfigError`, so a
    typo is never silently ignored.
    """

    server: ServerSettings = field(default_factory=ServerSettings)
    provider: ProviderSettings = field(default_factory=ProviderSettings)
    google: GoogleSettings = field(default_factory=GoogleSettings)


def load_local_config(path: str | Path | None = None) -> LocalConfig:
    """Read the machine-local settings file, or return empty settings."""
    target = Path(path) if path is not None else LOCAL_CONFIG_PATH
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return LocalConfig()
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{target} must contain a JSON object")

    server = _settings_section(raw, "server", target,
                               ("host", "port", "allow_hosts", "context_tokens"))
    provider = _settings_section(raw, "provider", target,
                                 ("name", "base_url", "model"))
    google = _settings_section(raw, "google", target,
                               ("client_secret", "redirect"))
    _reject_unknown(raw, ("server", "provider", "google"), target)

    return LocalConfig(
        server=ServerSettings(
            host=_optional_str(server, "host", "server", target),
            port=_optional_int(server, "port", "server", target,
                               minimum=0, maximum=65535),
            allow_hosts=_str_list(server, "allow_hosts", "server", target),
            context_tokens=_optional_int(server, "context_tokens", "server",
                                         target, minimum=0),
        ),
        provider=ProviderSettings(
            name=_optional_str(provider, "name", "provider", target),
            base_url=_optional_str(provider, "base_url", "provider", target),
            model=_optional_str(provider, "model", "provider", target),
        ),
        google=GoogleSettings(
            client_secret=_optional_str(google, "client_secret", "google",
                                        target),
            redirect=_optional_str(google, "redirect", "google", target),
        ),
    )


def _settings_section(raw: dict, key: str, target: Path,
                      allowed: tuple[str, ...]) -> dict:
    """One optional object from local.json, with unknown keys rejected."""
    value = raw.get(key, {})
    if not isinstance(value, dict):
        raise ConfigError(f"{target}: {key!r} must be an object")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ConfigError(f"{target}: unknown {key} setting(s): "
                          f"{', '.join(unknown)}")
    return value


def _reject_unknown(raw: dict, allowed: tuple[str, ...], target: Path) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise ConfigError(f"{target}: unknown setting(s): {', '.join(unknown)}")


def _optional_str(section: dict, key: str, where: str, target: Path) -> str | None:
    value = section.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{target}: {where}.{key} must be a non-empty string")
    return value.strip()


def _optional_int(section: dict, key: str, where: str, target: Path,
                  minimum: int | None = None,
                  maximum: int | None = None) -> int | None:
    value = section.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{target}: {where}.{key} must be an integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{target}: {where}.{key} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{target}: {where}.{key} must be at most {maximum}")
    return value


def _str_list(section: dict, key: str, where: str,
              target: Path) -> tuple[str, ...]:
    value = section.get(key, [])
    if not isinstance(value, list):
        raise ConfigError(f"{target}: {where}.{key} must be a list of strings")
    entries: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(f"{target}: {where}.{key} must be a list of "
                              "non-empty strings")
        entries.append(item.strip())
    return tuple(entries)


def load_text(path: str | Path) -> str:
    """Read a plain-text file (the system prompt) and refuse an empty one."""
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"prompt file not found: {target}") from None
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc
    if not text.strip():
        raise ConfigError(f"prompt file is empty: {target}")
    return text


def load_tool_schemas(path: str | Path) -> list[dict[str, Any]]:
    """Read tool schemas from `{"tools": [...]}` (or a bare list) and validate shape."""
    target = Path(path)
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"tool schema file not found: {target}") from None
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{target} is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"could not read {target}: {exc}") from exc

    specs = data.get("tools") if isinstance(data, dict) else data
    if not isinstance(specs, list) or not specs:
        raise ConfigError(f'{target} must contain a non-empty "tools" list')

    seen: set[str] = set()
    for index, spec in enumerate(specs):
        where = f"{target}: tool #{index}"
        if not isinstance(spec, dict):
            raise ConfigError(f"{where} must be an object")
        for key in ("name", "description", "parameters"):
            if key not in spec:
                raise ConfigError(f"{where} is missing {key!r}")
        if not isinstance(spec["name"], str) or not spec["name"].strip():
            raise ConfigError(f"{where} has an invalid 'name'")
        if not isinstance(spec["description"], str) or not spec["description"].strip():
            # The description *is* the prompt; an empty one is a bug, not a default.
            raise ConfigError(f"{where} ({spec['name']}) needs a description")
        if not isinstance(spec["parameters"], dict):
            raise ConfigError(f"{where} ({spec['name']}) 'parameters' must be an object")
        if spec["name"] in seen:
            raise ConfigError(f"{where}: duplicate tool name {spec['name']!r}")
        seen.add(spec["name"])
    return specs
