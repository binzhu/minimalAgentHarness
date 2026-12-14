"""SearXNG: a self-hosted metasearch instance, queried over its JSON API.

Docs: https://docs.searxng.org/dev/search_api.html

The instance must have the JSON format enabled (`search.formats` includes
`json` in `settings.yml`), otherwise it answers with HTML and `get_json` fails
with "did not return JSON". A search is a GET of

    {base_url}/search?q=<query>&format=json

with no credentials; `base_url` is the root of the instance, for example
`http://localhost:8080` or `https://search.example.com`. Hits arrive in
`results`, each with `title`, `url` and `content`; some instances report a
per-request failure in an `error` field instead.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from .base import SearchError, SearchProvider, SearchRequest, SearchResult, get_json

MAX_RESULTS = 10  # SearXNG returns one page; the tool asks for at most 10


class SearxngProvider(SearchProvider):
    name = "searxng"
    settings_keys = ("base_url",)
    requires_api_key = False  # self-hosted; the instance itself is the credential

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        base_url = str(settings.get("base_url") or "").strip()
        if not base_url:
            raise SearchError("searxng: base_url is empty")
        self.base_url = base_url.rstrip("/")

    def search(self, request: SearchRequest) -> list[SearchResult]:
        limit = min(max(1, int(request.max_results)), MAX_RESULTS)
        query = urlencode({"q": request.query, "format": "json"})
        data = get_json(f"{self.base_url}/search?{query}")
        if data.get("error"):
            raise SearchError(f"searxng: {data['error']}")
        hits = data.get("results") or []
        if not isinstance(hits, list):
            raise SearchError("searxng: 'results' was not a list")
        results: list[SearchResult] = []
        for hit in hits:
            if not isinstance(hit, dict):
                continue
            url = str(hit.get("url") or "").strip()
            if not url:
                continue
            results.append(
                SearchResult(
                    title=str(hit.get("title") or "").strip(),
                    url=url,
                    snippet=str(hit.get("content") or "").strip(),
                )
            )
            if len(results) >= limit:
                break
        return results
