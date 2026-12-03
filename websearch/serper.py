"""Serper.dev: Google results as JSON, one API key, posted rather than fetched.

Docs: https://serper.dev — the query goes in a POST body and the key in an
`X-API-KEY` header, which is the only real difference from SerpApi. Hits arrive
in `organic`, each with `title`, `link` and `snippet`; a failure comes back
non-200 with `{"message": "...", "statusCode": ...}`, which `post_json` already
turns into a `SearchError` carrying that message.
"""

from __future__ import annotations

from typing import Any

from .base import SearchError, SearchProvider, SearchRequest, SearchResult, post_json

ENDPOINT = "https://google.serper.dev/search"
MAX_RESULTS = 10  # one Serper page; enough for the model, cheap to ask for


class SerperProvider(SearchProvider):
    name = "serper"
    settings_keys = ("api_key",)

    def __init__(self, settings: dict[str, Any]) -> None:
        super().__init__(settings)
        key = str(settings.get("api_key") or "").strip()
        if not key:
            raise SearchError("serper: api_key is empty")
        self.api_key = key

    def search(self, request: SearchRequest) -> list[SearchResult]:
        limit = min(max(1, int(request.max_results)), MAX_RESULTS)
        data = post_json(
            ENDPOINT,
            {"q": request.query, "num": limit},
            headers={"X-API-KEY": self.api_key},
        )
        hits = data.get("organic") or []
        if not isinstance(hits, list):
            raise SearchError("serper: 'organic' was not a list")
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
