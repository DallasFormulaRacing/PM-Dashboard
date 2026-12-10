"""PostgreSQL full-text search with an unstemmed path for identifiers."""

import asyncio
from collections.abc import Mapping

from sqlalchemy import text

from app.domain.evidence import RetrievedChunk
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

_WEBSEARCH_QUERIES = """
    SELECT websearch_to_tsquery('english', :q) AS english,
           websearch_to_tsquery('simple', :q) AS simple
"""

# Build OR queries from lexemes. Use English to identify stopwords for the unstemmed path too.
_FALLBACK_QUERIES = """
    SELECT (
        SELECT CAST(string_agg(quote_literal(term), ' | ') AS tsquery)
        FROM unnest(tsvector_to_array(to_tsvector('english', :q))) AS terms(term)
    ) AS english, (
        SELECT CAST(string_agg(quote_literal(term), ' | ') AS tsquery)
        FROM unnest(tsvector_to_array(to_tsvector('simple', :q))) AS terms(term)
        WHERE length(to_tsvector('english', term)) > 0
    ) AS simple
"""


class KeywordRetriever:
    def __init__(self, session_factory: SessionFactory) -> None:
        self._sessions = session_factory

    async def retrieve(
        self, question: str, *, filters: RetrievalFilters | None = None, limit: int = 30,
    ) -> list[RetrievedChunk]:
        if limit <= 0:
            return []
        where, params = document_filters(filters)
        bindings = {**params, "q": clean_search_question(question), "limit": limit}
        return await asyncio.to_thread(self._search, where, bindings)

    def _search(self, where: str, bindings: Mapping[str, object]) -> list[RetrievedChunk]:
        hits = self._query(_WEBSEARCH_QUERIES, where, bindings)
        return hits or self._query(_FALLBACK_QUERIES, where, bindings)

    def _query(
        self, queries: str, where: str, bindings: Mapping[str, object],
    ) -> list[RetrievedChunk]:
        statement = text(f"""
            WITH queries AS ({queries})
            SELECT {CHUNK_COLUMNS},
                   GREATEST(ts_rank_cd(c.text_search, q.english),
                            ts_rank_cd(s.tokens, q.simple)) AS score
            {AUTHORIZED_DOCUMENTS}
            {CHUNK_JOIN}
            CROSS JOIN queries q
            CROSS JOIN LATERAL (SELECT to_tsvector('simple', c.content) AS tokens) s
            WHERE {where}
              AND (c.text_search @@ q.english OR s.tokens @@ q.simple)
            ORDER BY score DESC, c.id
            LIMIT :limit
        """)
        return fetch_chunks(self._sessions, statement, bindings, "keyword")
