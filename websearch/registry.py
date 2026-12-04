"""The provider table. The only list that needs editing to add a backend.

The key is what goes in `websearch/config.json`, which is why it is short and
stable (`"serp"`), while the class is free to be named after the vendor.
"""

from __future__ import annotations

from .base import SearchProvider
from .contextdev import ContextDevProvider
from .serpapi import SerpApiProvider
from .serper import SerperProvider

PROVIDERS: dict[str, type[SearchProvider]] = {
    ContextDevProvider.name: ContextDevProvider,
    SerpApiProvider.name: SerpApiProvider,
    SerperProvider.name: SerperProvider,
}
