"""The provider table. The only list that needs editing to add a backend.

The key is what goes in the `tools.websearch.provider` field of
`config/server.json`, which is why it is short and stable (`"serp"`), while the class is free to be
named after the vendor.
"""

from __future__ import annotations

from .base import SearchProvider
from .contextdev import ContextDevProvider
from .searxng import SearxngProvider
from .serpapi import SerpApiProvider
from .serper import SerperProvider

PROVIDERS: dict[str, type[SearchProvider]] = {
    ContextDevProvider.name: ContextDevProvider,
    SearxngProvider.name: SearxngProvider,
    SerpApiProvider.name: SerpApiProvider,
    SerperProvider.name: SerperProvider,
}
