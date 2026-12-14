"""SerpApi: Google results as JSON, one API key, no other settings.

Docs: https://serpapi.com/search-api — the `organic_results` array holds what
the model needs. SerpApi returns `200` for some failures with `"error"` in the
body, and a non-200 `HTTPError` for others (`get_json` already unwraps those),
so both shapes are checked here.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from .base import SearchError, SearchProvider, SearchRequest, SearchResult, get_json

ENDPOINT = "https://serpapi.com/search.json"
MAX_RESULTS = 10  # one SerpApi page; enough for the model, cheap to ask for


class SerpApiProvider(SearchProvider):
    name = "serp"
    settings_keys = ("api_key",)

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        key = str(settings.get("api_key") or "").strip()
        if not key:
            raise SearchError("serp: api_key is empty")
        self.api_key = key

    def search(self, request: SearchRequest) -> list[SearchResult]:
        limit = min(max(1, int(request.max_results)), MAX_RESULTS)
        query = urlencode(
            {
                "engine": "google",
                "q": request.query,
                "num": limit,
                "hl": "en",
                "api_key": self.api_key,
            }
        )
        data = get_json(f"{ENDPOINT}?{query}")
        if data.get("error"):
            raise SearchError(f"serp: {data['error']}")
        hits = data.get("organic_results") or []
        if not isinstance(hits, list):
            raise SearchError("serp: 'organic_results' was not a list")
        results: list[SearchResult] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            url = str(hit.get("link") or hit.get("url") or "").strip()
            if not url:
                continue
            results.append(
                SearchResult(
                    title=str(hit.get("title") or "").strip(),
                    url=url,
                    snippet=str(hit.get("snippet") or "").strip(),
                )
            )
            if len(results) >= limit:
                break
        return results
