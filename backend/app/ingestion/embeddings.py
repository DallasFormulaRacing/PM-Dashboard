"""Embedding provider interfaces and implementations.

Implementations: ``GeminiEmbeddingProvider`` (live) and ``FakeEmbeddingProvider``
(deterministic, offline tests). Vectors returned are always L2-normalized and
exactly ``dimensions`` long.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
import unicodedata
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import httpx

from app.providers.rate_limit import Clock, GeminiRequester, GeminiRequestError, Sleep

if TYPE_CHECKING:
    from app.config import Settings


class EmbeddingError(RuntimeError):
    """Embedding failed; callers must not persist partial results. Never contains secrets."""


@runtime_checkable
class EmbeddingProvider(Protocol):
    model: str
    dimensions: int

    async def embed_documents(
        self, texts: Sequence[str], titles: Sequence[str | None] | None = None,
    ) -> list[list[float]]:
        """Embed corpus chunks (task type: retrieval document), preserving order."""
        ...

    async def embed_query(self, text: str) -> list[float]:
        """Embed a user question (task type: retrieval query)."""
        ...


_BATCH_SIZE = 100


def _check_title_count(texts: Sequence[str], titles: Sequence[str | None] | None) -> None:
    if titles is not None and len(titles) != len(texts):
        raise EmbeddingError("Embedding titles must match the number of texts")


def _normalize(values: list[float]) -> list[float]:
    if not all(math.isfinite(value) for value in values):
        raise EmbeddingError("Embedding vector contains non-finite values")
    scale = max(map(abs, values), default=0.0)
    if scale == 0:
        raise EmbeddingError("Embedding vector has zero length")
    scaled = [value / scale for value in values]
    norm = math.hypot(*scaled)
    return [value / norm for value in scaled]


def _embedding_values(embedding: object, dimensions: int) -> list[float]:
    values = embedding.get("values") if isinstance(embedding, dict) else None
    if not isinstance(values, list) or len(values) != dimensions:
        raise EmbeddingError("Gemini returned an embedding with unexpected dimensions")
    if any(type(value) not in (int, float) for value in values):
        raise EmbeddingError("Gemini returned an embedding with non-numeric values")
    try:
        return _normalize([float(value) for value in values])
    except OverflowError:
        raise EmbeddingError("Embedding vector contains non-finite values") from None


class GeminiEmbeddingProvider:
    def __init__(
        self, api_key: str, model: str, dimensions: int, base_url: str, rpm: int,
        timeout: float, client: httpx.AsyncClient | None = None, *,
        sleep: Sleep = asyncio.sleep, clock: Clock = time.monotonic,
    ) -> None:
        if dimensions <= 0:
            raise EmbeddingError("Embedding dimensions must be positive")
        self.model = model
        self.dimensions = dimensions
        self._requester = GeminiRequester(
            api_key, base_url, rpm, timeout, client, sleep=sleep, clock=clock,
        )

    async def embed_documents(
        self, texts: Sequence[str], titles: Sequence[str | None] | None = None,
    ) -> list[list[float]]:
        _check_title_count(texts, titles)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), _BATCH_SIZE):
            stop = min(start + _BATCH_SIZE, len(texts))
            requests = [
                self._request(
                    texts[i], "RETRIEVAL_DOCUMENT", titles[i] if titles is not None else None,
                )
                for i in range(start, stop)
            ]
            vectors.extend(await self._embed_batch(requests))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self._embed_batch([self._request(text, "RETRIEVAL_QUERY")])
        return vectors[0]

    def _request(self, text: str, task_type: str, title: str | None = None) -> dict[str, Any]:
        request = {
            "model": f"models/{self.model.removeprefix('models/')}",
            "content": {"parts": [{"text": text}]},
            "taskType": task_type,
            "outputDimensionality": self.dimensions,
        }
        if title is not None:
            request["title"] = title
        return request

    async def _embed_batch(self, requests: list[dict[str, Any]]) -> list[list[float]]:
        try:
            payload = await self._requester.post(
                self.model, "batchEmbedContents", {"requests": requests},
            )
        except GeminiRequestError as error:
            raise EmbeddingError(str(error)) from None
        embeddings = payload.get("embeddings")
        if not isinstance(embeddings, list) or len(embeddings) != len(requests):
            raise EmbeddingError("Gemini returned an unexpected number of embeddings")
        return [_embedding_values(embedding, self.dimensions) for embedding in embeddings]


class FakeEmbeddingProvider:
    def __init__(self, dimensions: int = 1536, model: str = "fake-embedding") -> None:
        if dimensions <= 0:
            raise EmbeddingError("Embedding dimensions must be positive")
        self.dimensions = dimensions
        self.model = model
        self.calls = 0
        self.texts_embedded = 0

    async def embed_documents(
        self, texts: Sequence[str], titles: Sequence[str | None] | None = None,
    ) -> list[list[float]]:
        _check_title_count(texts, titles)
        self.calls += 1
        self.texts_embedded += len(texts)
        return [self._embed(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        self.calls += 1
        self.texts_embedded += 1
        return self._embed(text)

    def _embed(self, text: str) -> list[float]:
        normalized = unicodedata.normalize("NFKC", text).casefold()
        tokens = re.findall(r"[^\W_]+", normalized) or [""]
        values = [0.0] * self.dimensions
        for token in tokens:
            digest = hashlib.sha256(token.encode()).digest()
            index = int.from_bytes(digest, "big") % self.dimensions
            values[index] += 1.0
        return _normalize(values)


def build_embedding_provider(settings: Settings) -> EmbeddingProvider:
    if settings.embedding_provider == "fake":
        return FakeEmbeddingProvider(dimensions=settings.embedding_dimensions)
    api_key = settings.gemini_api_key.get_secret_value().strip() if settings.gemini_api_key else ""
    if not api_key:
        raise EmbeddingError("GEMINI_API_KEY is required for Gemini embeddings")
    return GeminiEmbeddingProvider(
        api_key=api_key,
        model=settings.embedding_model,
        dimensions=settings.embedding_dimensions,
        base_url=settings.gemini_api_base_url,
        rpm=settings.gemini_requests_per_minute,
        timeout=settings.model_request_timeout_seconds,
    )
