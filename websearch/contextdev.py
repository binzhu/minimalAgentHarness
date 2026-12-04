"""Context.dev: web search, scraping and extraction behind one API.

Docs: https://docs.context.dev/api-reference/web-scraping/search

The query and the number of hits go in a JSON body to
`POST https://api.context.dev/v1/web/search`. With a key the key is a bearer
token; without one the endpoint still answers basic searches, rate limited and
unbilled, which is why this provider is allowed to start with an empty key.
Hits arrive in `results`, each with `url`, `title` and `description`; errors
come back non-200 with `message`, which `post_json` already turns into a
`SearchError`.
"""

from __future__ import annotations

from typing import Any

from .base import SearchError, SearchProvider, SearchRequest, SearchResult, post_json

ENDPOINT = "https://api.context.dev/v1/web/search"
MAX_RESULTS = 10  # the tool asks for at most 10; no reason to buy more


class ContextDevProvider(SearchProvider):
    name = "contextdev"
    settings_keys = ("api_key",)
    requires_api_key = False  # the free tier answers keyless searches

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        self.api_key = str(settings.get("api_key") or "").strip()

    def search(self, request: SearchRequest) -> list[SearchResult]:
        limit = min(max(1, int(request.max_results)), MAX_RESULTS)
        headers = (
            {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        )
        data = post_json(
            ENDPOINT,
            {"query": request.query, "numResults": limit},
            headers=headers,
        )
        hits = data.get("results") or []
        if not isinstance(hits, list):
            raise SearchError("contextdev: 'results' was not a list")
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
                    snippet=str(hit.get("description") or "").strip(),
                )
            )
            if len(results) >= limit:
                break
        return results
