"""Embedding client: text in, number vectors out, over plain HTTP.

One job: call an OpenAI-compatible `/embeddings` endpoint (Ollama serves one)
and compare two vectors. No files or store logic here; the derived vector
cache lives in `vectors.py`. Every failure raises `EmbedError`, so callers can
fall back to keyword matching.

No pip dependency: the request goes through `urllib.request`, like
`agent/providers.py`.
"""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from typing import Any

DEFAULT_TIMEOUT = 5.0
BATCH_SIZE = 32


class EmbedError(RuntimeError):
    """Raised when the embedding endpoint cannot be reached or answers junk."""


def cosine(a: list[float], b: list[float]) -> float:
    """Similarity of two vectors: 1 is same direction, 0 is unrelated."""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if norm_a == 0.0 or norm_b == 0.0:
        return 0.0
    return dot / (norm_a * norm_b)


class EmbeddingClient:
    """One OpenAI-compatible embeddings endpoint (Ollama, OpenAI, ...)."""

    def __init__(self, base_url: str, model: str, *,
                 api_key: str | None = None,
                 timeout: float = DEFAULT_TIMEOUT) -> None:
        self.base_url = str(base_url).rstrip("/")
        self.model = str(model)
        self.api_key = api_key or "ollama"
        self.timeout = float(timeout)

    def embed(self, texts: list[str]) -> list[list[float]]:
        """Vectors for `texts`, in the same order. Raises `EmbedError`."""
        items = [str(text or "") for text in texts]
        if not items:
            return []
        vectors: list[list[float]] = []
        for start in range(0, len(items), BATCH_SIZE):
            vectors.extend(self._embed_batch(items[start:start + BATCH_SIZE]))
        return vectors

    def _embed_batch(self, texts: list[str]) -> list[list[float]]:
        payload: dict[str, Any] = {"model": self.model, "input": texts}
        request = urllib.request.Request(
            f"{self.base_url}/embeddings",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                body = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise EmbedError(
                f"HTTP {exc.code} from {self.base_url}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            raise EmbedError(
                f"embedding request to {self.base_url} failed: {exc}") from exc

        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or len(data) != len(texts):
            raise EmbedError("unexpected embedding response shape")
        rows = sorted(
            data,
            key=lambda row: row.get("index", 0) if isinstance(row, dict) else 0,
        )
        vectors: list[list[float]] = []
        for row in rows:
            vector = row.get("embedding") if isinstance(row, dict) else None
            if not isinstance(vector, list) or not vector:
                raise EmbedError("embedding response has no vector")
            vectors.append([float(value) for value in vector])
        return vectors


__all__ = ["BATCH_SIZE", "DEFAULT_TIMEOUT", "EmbedError", "EmbeddingClient",
           "cosine"]
