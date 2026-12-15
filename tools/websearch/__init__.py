"""Web search: one interface, one file per provider.

The model sees a single `web_search` tool and never learns which vendor answers
it — switching backends is a configuration edit, not a prompt change. The parts:

* `base.py`      — `SearchRequest` / `SearchResult` / `SearchProvider` (the interface)
* `contextdev.py` — the Context.dev implementation
* `serpapi.py`   — the SerpApi implementation
* `serper.py`    — the Serper.dev implementation
* `searxng.py`   — the self-hosted SearXNG implementation
* `registry.py`  — provider name → class; adding a backend is one line here
* `config.py`    — reads the `tools.websearch` block; `"provider"` picks the backend

`build_provider()` is the whole entry point:

```python
provider = build_provider(settings)   # None when no key is configured
provider.search(SearchRequest("..."))
```
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .base import (
    SearchConfigError,
    SearchError,
    SearchProvider,
    SearchRequest,
    SearchResult,
    format_results,
)
from .config import load_config
from .registry import PROVIDERS


def build_provider(
    source: str | Path | dict[str, Any] | None = None,
) -> SearchProvider | None:
    """The configured backend, or `None` if web search has not been set up."""
    choice = load_config(source)
    if choice is None:
        return None
    settings, name = choice
    try:
        return PROVIDERS[name](settings)
    except SearchError as exc:
        raise SearchConfigError(str(exc)) from exc


__all__ = [
    "PROVIDERS",
    "SearchConfigError",
    "SearchError",
    "SearchProvider",
    "SearchRequest",
    "SearchResult",
    "build_provider",
    "format_results",
    "load_config",
]
