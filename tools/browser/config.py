"""Configuration for the browser tool, from the `tools.browser` block of
`config/server.json`.

The `engine` field chooses which implementation runs behind the one
`browser` tool:

* `"custom"`     — the dependency-free CDP driver in `custom/`;
* `"browseruse"` — the third-party `browser-use` package, adapted in
  `browseruse/`.

Everything shared by both engines (`chrome`, `headless`, `timeout_seconds`)
lives at the top level of the block; each engine's own knobs live under
`"custom"` and `"browseruse"`. The step budget is the exception:
`agents/browser/agent.json` overrides both engines' `max_steps`, so one profile
value covers either engine; the blocks below are fallbacks for a tool built
without a profile. The old flat `max_steps`, `max_page_chars`, `user_agent` and
`headers` keys are still accepted as the `custom` block.

Same rules as `tools/websearch/config.py`, for the same reasons:

* no block at all → the browser tool is simply not offered;
* a `chrome` path that is set but missing → `BrowserConfigError`, because that
  is a typo, not a default;
* `chrome` empty means "find one": `$CHROME_PATH`, then the usual names on
  `$PATH`, then the usual install locations;
* nothing found → `find_chrome` returns `None`; the custom engine then skips
  the tool, while the browseruse engine may still resolve a browser itself.

`load_config(source)` accepts the `tools.browser` object from `config/server.json`
or a path to a standalone JSON file, so the module stays workable on its own.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_SOURCE = "config/server.json tools.browser"

ENGINE_CUSTOM = "custom"
ENGINE_BROWSER_USE = "browseruse"
# The engine was once named "browser-use", after the package. Old configs
# still load; the value is rewritten to `ENGINE_BROWSER_USE` below.
_ENGINE_ALIASES = {"browser-use": ENGINE_BROWSER_USE}
ENGINES = (ENGINE_CUSTOM, ENGINE_BROWSER_USE)

# Where a Chrome-family browser usually is, for the platforms this runs on.
# `$PATH` is searched first; these catch the macOS app bundle and Windows
# installs, which do not put anything on `$PATH`.
_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "chrome",
    "microsoft-edge",
    "microsoft-edge-stable",
    "brave-browser",
)
_ABSOLUTE = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "C:/Program Files/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Google/Chrome/Application/chrome.exe",
    "C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe",
)

_SHARED_KEYS = ("engine", "chrome", "headless", "timeout_seconds")
_LEGACY_KEYS = ("max_steps", "max_page_chars", "user_agent", "headers")
_ENGINE_BLOCKS = ("custom", "browseruse")
_KEYS = _SHARED_KEYS + _ENGINE_BLOCKS + _LEGACY_KEYS

_CUSTOM_KEYS = ("max_steps", "max_page_chars", "user_agent", "headers")
_BROWSER_USE_KEYS = (
    "max_steps",
    "timeout_seconds",
    "use_vision",
    "judge",
    "model",
    "api_key",
    "base_url",
)


class BrowserConfigError(RuntimeError):
    """The browser configuration is malformed, or names a missing executable."""


@dataclass(frozen=True)
class CustomConfig:
    """Knobs for the dependency-free CDP engine."""

    max_steps: int = 8
    max_page_chars: int = 6000
    # Compatibility knobs, not an anti-bot mechanism. A site may serve a
    # different layout or consent banner to a headless UA; these let that be
    # adjusted. They cannot defeat a server-side block (see README).
    user_agent: str = ""
    headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class BrowserUseConfig:
    """Knobs for the third-party engine.

    `model`, `api_key` and `base_url` empty mean "use the main agent's
    provider", which is also the common case for a local model. `use_vision`
    and `judge` default off: the custom engine is text-only, and browser-use
    only runs its judge when vision is on, so this keeps the two engines
    comparable and avoids a screenshot plus an extra model call.
    """

    max_steps: int = 30
    # The whole browse, not one page operation: browser-use runs model-written
    # Python between steps, so its budget is minutes, not seconds.
    timeout_seconds: int = 600
    use_vision: bool = False
    judge: bool = False
    model: str = ""
    api_key: str = ""
    base_url: str = ""


@dataclass(frozen=True)
class BrowserConfig:
    """Everything the browser tool needs that is a local choice.

    `chrome` is the configured *string*, not a resolved path: `find_chrome`
    does the resolving, so an explicit path and a search can be reported
    differently (one is a typo, the other is a machine with no browser).
    """

    engine: str = ENGINE_CUSTOM
    chrome: str = ""
    headless: bool = True
    timeout_seconds: int = 30
    custom: CustomConfig = field(default_factory=CustomConfig)
    browser_use: BrowserUseConfig = field(default_factory=BrowserUseConfig)


def load_config(
    source: str | Path | dict[str, Any] | None = None,
) -> BrowserConfig | None:
    """Return the browser settings, or `None` when the tool is not set up.

    `source` is the `tools.browser` object from config/server.json, or a path
    to a standalone JSON file. `None` means no block is configured.
    """
    if source is None:
        return None
    if isinstance(source, dict):
        raw = dict(source)
        target = DEFAULT_SOURCE
    elif isinstance(source, (str, Path)):
        path = Path(source)
        target = str(path)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise BrowserConfigError(f"could not read {target}: {exc}") from exc
        try:
            raw = json.loads(_strip_comments(text))
        except json.JSONDecodeError as exc:
            raise BrowserConfigError(f"{target} is not valid JSON: {exc}") from exc
    else:
        raise BrowserConfigError(
            f"{DEFAULT_SOURCE} must be an object or a file path"
        )

    if not isinstance(raw, dict):
        raise BrowserConfigError(f"{target} must contain a JSON object")
    if not raw:
        return None

    # Rename the old engine block before the unknown-key check, so a config
    # written before the rename keeps working.
    if "browser-use" in raw:
        if "browseruse" in raw:
            raise BrowserConfigError(
                f'{target}: use one of "browseruse" or "browser-use", not both'
            )
        raw["browseruse"] = raw.pop("browser-use")

    unknown = sorted(set(raw) - set(_KEYS))
    if unknown:
        raise BrowserConfigError(
            f"{target}: unknown setting(s): {', '.join(unknown)}. "
            f"Known: {', '.join(_KEYS)}"
        )

    engine = raw.get("engine", ENGINE_CUSTOM)
    engine = _ENGINE_ALIASES.get(engine, engine)
    if engine not in ENGINES:
        raise BrowserConfigError(
            f'{target}: engine must be "custom" or "browseruse", not {engine!r}'
        )

    chrome = raw.get("chrome", "")
    if not isinstance(chrome, str):
        raise BrowserConfigError(f"{target}: chrome must be a path string")

    headless = raw.get("headless", True)
    if not isinstance(headless, bool):
        raise BrowserConfigError(f"{target}: headless must be true or false")

    if "custom" in raw and any(key in raw for key in _LEGACY_KEYS):
        raise BrowserConfigError(
            f'{target}: use either the "custom" block or the old flat '
            "max_steps/max_page_chars/user_agent/headers keys, not both"
        )

    if "custom" in raw:
        custom_raw = raw["custom"]
        custom_prefix = "custom."
        custom_where = '"custom"'
    else:
        custom_raw = {key: raw[key] for key in _LEGACY_KEYS if key in raw}
        custom_prefix = ""
        custom_where = "the top level"
    custom = _parse_custom(custom_raw, target, custom_prefix, custom_where)
    upstream = _parse_browser_use(raw.get("browseruse", {}), target)

    return BrowserConfig(
        engine=engine,
        chrome=chrome.strip(),
        headless=headless,
        timeout_seconds=_bounded_int(raw, "timeout_seconds", 30, 5, 120, target),
        custom=custom,
        browser_use=upstream,
    )


def find_chrome(configured: str = "") -> str | None:
    """Resolve the browser executable, or `None` when this machine has none.

    An explicit path is trusted only if it exists and is executable: a bad
    path is reported, never silently replaced by a browser that happens to
    be on `$PATH`, because the operator asked for a specific one.
    """
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise BrowserConfigError(
            "config/server.json tools.browser.chrome is not an executable "
            f"file: {configured}"
        )

    from_env = os.environ.get("CHROME_PATH", "").strip()
    if from_env:
        candidate = Path(from_env).expanduser()
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    for name in _CANDIDATES:
        found = shutil.which(name)
        if found:
            return found
    for where in _ABSOLUTE:
        if Path(where).is_file():
            return where
    return None


def _parse_custom(raw: Any, target: str, prefix: str, where: str) -> CustomConfig:
    if not isinstance(raw, dict):
        raise BrowserConfigError(f"{target}: {where} must be an object")
    _reject_unknown(raw, _CUSTOM_KEYS, target, where)

    user_agent = raw.get("user_agent", "")
    if not isinstance(user_agent, str):
        raise BrowserConfigError(f"{target}: {prefix}user_agent must be a string")

    return CustomConfig(
        max_steps=_bounded_int(raw, "max_steps", 8, 1, 100, target, prefix),
        max_page_chars=_bounded_int(
            raw, "max_page_chars", 6000, 500, 20000, target, prefix
        ),
        user_agent=user_agent.strip(),
        headers=_headers(raw, target, prefix),
    )


def _parse_browser_use(raw: Any, target: str) -> BrowserUseConfig:
    if not isinstance(raw, dict):
        raise BrowserConfigError(f'{target}: "browseruse" must be an object')
    _reject_unknown(raw, _BROWSER_USE_KEYS, target, '"browseruse"')

    for key in ("use_vision", "judge"):
        value = raw.get(key, False)
        if not isinstance(value, bool):
            raise BrowserConfigError(f"{target}: browseruse.{key} must be true or false")

    strings = {}
    for key in ("model", "api_key", "base_url"):
        value = raw.get(key, "")
        if not isinstance(value, str):
            raise BrowserConfigError(f"{target}: browseruse.{key} must be a string")
        strings[key] = value.strip()

    return BrowserUseConfig(
        max_steps=_bounded_int(raw, "max_steps", 30, 1, 100, target, "browseruse."),
        timeout_seconds=_bounded_int(
            raw, "timeout_seconds", 600, 30, 1700, target, "browseruse."
        ),
        use_vision=raw.get("use_vision", False),
        judge=raw.get("judge", False),
        **strings,
    )


def _reject_unknown(raw: dict, allowed: tuple[str, ...], target: str, where: str) -> None:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise BrowserConfigError(
            f"{target}: unknown setting(s) in {where}: {', '.join(unknown)}. "
            f"Known: {', '.join(allowed)}"
        )


def _headers(raw: dict, target: str, prefix: str = "") -> dict[str, str]:
    """Extra HTTP headers, validated enough that Chrome cannot be sent junk."""
    value = raw.get("headers", {})
    if not isinstance(value, dict):
        raise BrowserConfigError(
            f'{target}: {prefix}headers must be an object of "Name": "value"'
        )
    headers: dict[str, str] = {}
    for name, header in value.items():
        if not isinstance(name, str) or not isinstance(header, str):
            raise BrowserConfigError(
                f"{target}: {prefix}header names and values must be strings"
            )
        name = name.strip()
        if not name or any(char in name for char in ":\r\n") or any(
            char in header for char in "\r\n"
        ):
            raise BrowserConfigError(f"{target}: invalid header {name!r}")
        headers[name] = header
    return headers


def _bounded_int(raw: dict, key: str, default: int, low: int, high: int,
                 target: str, prefix: str = "") -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise BrowserConfigError(f"{target}: {prefix}{key} must be an integer")
    if not low <= value <= high:
        raise BrowserConfigError(
            f"{target}: {prefix}{key} must be between {low} and {high}"
        )
    return value


def _strip_comments(text: str) -> str:
    """Drop whole-line `//` comments; JSON has none, hand-edited files want them."""
    return "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("//")
    )
