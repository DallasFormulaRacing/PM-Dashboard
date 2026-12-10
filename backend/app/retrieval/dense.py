"""Exact cosine search over authorized chunk embeddings."""

import asyncio

from pgvector.sqlalchemy import Vector
from sqlalchemy import bindparam, text

from app.domain.evidence import RetrievedChunk
from app.ingestion.embeddings import EmbeddingProvider
from app.retrieval.base import RetrievalFilters
from app.retrieval.sql import (
    AUTHORIZED_DOCUMENTS,
    CHUNK_COLUMNS,
    CHUNK_JOIN,
    SessionFactory,
    clean_search_question,
    document_filters,
    fetch_chunks,
)


class DenseRetriever:
    def __init__(self, session_factory: SessionFactory, embedder: EmbeddingProvider) -> None:
        self._sessions = session_factory
        self._embedder = embedder

    async def retrieve(
        self, question: str, *, filters: RetrievalFilters | None = None, limit: int = 30,
    ) -> list[RetrievedChunk]:
        if limit <= 0:
            return []
        embedding = await self._embedder.embed_query(clean_search_question(question))
        assert len(embedding) == self._embedder.dimensions, "Unexpected query embedding dimensions"
        where, params = document_filters(filters)
        statement = text(f"""
            SELECT {CHUNK_COLUMNS}, 1 - (c.embedding <=> CAST(:q AS vector)) AS score
            {AUTHORIZED_DOCUMENTS}
            {CHUNK_JOIN}
            WHERE {where} AND c.embedding_model = :model
            ORDER BY c.embedding <=> CAST(:q AS vector), c.id
            LIMIT :limit
        """).bindparams(bindparam("q", type_=Vector(1536)))
        bindings = {**params, "q": embedding, "model": self._embedder.model, "limit": limit}
        return await asyncio.to_thread(fetch_chunks, self._sessions, statement, bindings, "dense")
