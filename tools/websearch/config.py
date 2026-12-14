"""Reads `tools/websearch/config.json`, where the backend is chosen by one flag.

Every provider block stays enabled, credentials included; the `"provider"` key
names the one in use. Switching backends is changing that single value, with no
commenting or uncommenting. JSON has no comments, but the file people edit by
hand badly wants them, so whole-line `//` comments are stripped before parsing.
That cannot damage a value: only a line whose first non-space characters are
`//` is dropped.

Rules, all enforced rather than guessed:

* no file at all, or an empty object → web search is simply not offered;
* `"provider"` must name a key in `registry.PROVIDERS`, and its block must exist;
* a selected block whose `api_key` is still empty → not configured yet, same as
  no file (unless the provider declares a keyless tier, as Context.dev and
  SearXNG do);
* an unknown top-level key, an unknown provider, an unknown setting, a missing
  provider block, or bad JSON → `SearchConfigError`, because that is a mistake,
  not a default.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import SearchConfigError
from .registry import PROVIDERS

CONFIG_PATH = Path(__file__).resolve().parent / "config.json"


def load_config(path: str | Path | None = None) -> tuple[dict[str, Any], str] | None:
    """Return `(settings, provider_name)`, or `None` when nothing is set up."""
    target = Path(path) if path is not None else CONFIG_PATH
    try:
        text = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SearchConfigError(f"could not read {target}: {exc}") from exc

    try:
        raw = json.loads(_strip_comments(text))
    except json.JSONDecodeError as exc:
        raise SearchConfigError(f"{target} is not valid JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise SearchConfigError(f"{target} must contain a JSON object")
    if not raw:
        return None

    unknown = sorted(set(raw) - set(PROVIDERS) - {"provider"})
    if unknown:
        raise SearchConfigError(
            f"{target}: unknown provider block(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(PROVIDERS))}"
        )

    name = raw.get("provider")
    if not isinstance(name, str) or not name.strip():
        raise SearchConfigError(
            f'{target}: add "provider": "<name>" to choose the backend. '
            f"Known: {', '.join(sorted(PROVIDERS))}"
        )
    name = name.strip()
    if name not in PROVIDERS:
        raise SearchConfigError(
            f'{target}: unknown provider {name!r}. '
            f"Known: {', '.join(sorted(PROVIDERS))}"
        )

    if name not in raw:
        raise SearchConfigError(f"{target}: no {name!r} block to configure it")
    settings = raw[name]
    if not isinstance(settings, dict):
        raise SearchConfigError(f"{target}: {name!r} must be an object")

    for block, values in raw.items():
        if block == "provider" or not isinstance(values, dict):
            continue
        unknown_keys = sorted(set(values) - set(PROVIDERS[block].settings_keys))
        if unknown_keys:
            raise SearchConfigError(
                f"{target}: unknown {block} setting(s): {', '.join(unknown_keys)}"
            )

    if (PROVIDERS[name].requires_api_key
            and not str(settings.get("api_key") or "").strip()):
        return None  # the block is there as a template, the key is not pasted yet
    return settings, name


def _strip_comments(text: str) -> str:
    """Drop whole-line `//` comments; leave every other line untouched."""
    kept = [
        line
        for line in text.splitlines()
        if not line.lstrip().startswith("//")
    ]
    return "\n".join(kept)
