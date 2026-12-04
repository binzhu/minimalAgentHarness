"""The web-search interface: what a search is asked for, and what comes back.

The model never sees this module. It sees one tool, `web_search`, whose
description lives in `config/tools.json`; which backend answers is a local
configuration choice. A provider is therefore an *implementation detail*:

* `SearchRequest` — the input: a query and how many results to return.
* `SearchResult` — the output: one ranked hit, as plain data.
* `SearchProvider` — the interface every provider file implements.

Adding a provider is one file here that subclasses `SearchProvider` and one
line in `registry.py`; nothing above this layer changes. Keep each provider's
parsing in its own file so that vendor-specific quirks stay out of the tool.

Failures are exceptions (`SearchError`), never a half-filled result list. The
tool layer turns them into an "ERROR: ..." string for the model, which is where
agent loops recover from mistakes.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

USER_AGENT = "miniagent/0.1"


class SearchError(RuntimeError):
    """A search failed in a way the model should be told about."""


class SearchConfigError(RuntimeError):
    """The web-search configuration file is missing, malformed, or unresolvable."""


@dataclass(frozen=True)
class SearchRequest:
    """What the model asked for, after the tool layer has validated it."""

    query: str
    max_results: int = 5


@dataclass(frozen=True)
class SearchResult:
    """One hit. `snippet` may be empty; `url` is what matters for citations."""

    title: str
    url: str
    snippet: str = ""


class SearchProvider(ABC):
    """One search backend, behind the shape the harness knows.

    `settings` is this provider's own block from the configuration file, so a
    provider reads only the keys it documents in `settings_keys`. Construction
    is the right place to reject a missing credential: a misconfigured provider
    should fail at startup, not on the model's first call.
    """

    name: ClassVar[str] = ""
    settings_keys: ClassVar[tuple[str, ...]] = ()
    # False for a backend that has a usable keyless tier: an empty block then
    # means "configured, without a key" instead of "not set up yet".
    requires_api_key: ClassVar[bool] = True

    def __init__(self, settings: dict[str, Any]) -> None:
        self.settings = settings

    @abstractmethod
    def search(self, request: SearchRequest) -> list[SearchResult]:
        """Run one search, or raise `SearchError`. Order is best-first."""


def format_results(results: list[SearchResult], request: SearchRequest) -> str:
    """Render hits as text for the model: ranked, with URLs it can cite."""
    if not results:
        return f'no results for "{request.query}"'
    lines = [f'{len(results)} result(s) for "{request.query}":']
    for index, hit in enumerate(results, start=1):
        lines.append(f"{index}. {_one_line(hit.title) or '(untitled)'}")
        lines.append(f"   {hit.url}")
        snippet = _one_line(hit.snippet)
        if snippet:
            lines.append(f"   {snippet}")
    return "\n".join(lines)


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def get_json(url: str, timeout: float = 15.0) -> dict[str, Any]:
    """GET a JSON document, turning every failure into `SearchError`."""
    request = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    return _read_json(request, timeout)


def post_json(
    url: str,
    payload: dict[str, Any],
    timeout: float = 15.0,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """POST a JSON body and read a JSON reply, failures as `SearchError`.

    Some providers (Serper) take the query in the body and the key in a header
    rather than in the URL, so both verbs live here and providers stay small.
    """
    merged = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    merged.update(headers or {})
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=merged,
        method="POST",
    )
    return _read_json(request, timeout)


def _read_json(request: urllib.request.Request, timeout: float) -> dict[str, Any]:
    """Send a prepared request and decode the JSON reply.

    A provider's error body usually explains itself ("Invalid API key"), so it
    is passed along: the difference between a bad key and a bad query is
    something the operator, and often the model, can act on.
    """
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        detail = _provider_message(exc.read().decode("utf-8", "replace"))
        raise SearchError(
            f"search provider returned HTTP {exc.code}{': ' + detail if detail else ''}"
        ) from None
    except (urllib.error.URLError, OSError) as exc:
        raise SearchError(f"could not reach the search provider: {exc}") from None
    try:
        data = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise SearchError("search provider did not return JSON") from None
    if not isinstance(data, dict):
        raise SearchError("search provider returned an unexpected JSON shape")
    return data


def _provider_message(body: str) -> str:
    """Pull `error` out of a provider's error body, or return a short excerpt."""
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return " ".join(body.split())[:200]
    if isinstance(payload, dict):
        for key in ("error", "message", "detail"):
            if payload.get(key):
                return str(payload[key])
    return ""
