"""Embedding provider interfaces and implementations.

Implementations: ``GeminiEmbeddingProvider`` (live) and ``FakeEmbeddingProvider``
(deterministic, offline tests). Vectors returned are always L2-normalized and
exactly ``dimensions`` long.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable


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
