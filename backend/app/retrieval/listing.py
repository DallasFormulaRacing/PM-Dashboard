"""Filtered record listing and status counts without embedding or ranking by text."""

import asyncio

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import TextClause

from app.domain.evidence import RetrievedChunk
from app.retrieval.base import RetrievalFilters
from app.retrieval.sql import (
    AUTHORIZED_DOCUMENTS,
    CHUNK_COLUMNS,
    FilterParams,
    RetrievalError,
    SessionFactory,
    document_filters,
    fetch_chunks,
)

# References retain merged sections even when the chunk's primary heading is different.
_REPRESENTATIVE_CHUNK = """
    JOIN LATERAL (
        SELECT id, content, heading_path, page_number, section_reference
        FROM rag.chunks
        CROSS JOIN LATERAL (
            SELECT (section_reference IS NOT DISTINCT FROM 'notion:properties'
                    OR 'Record properties' = ANY(heading_path)
                    OR "references" @> '[{"section_reference": "notion:properties"}]'
                    OR "references" @> '[{"heading_path": ["Record properties"]}]') AS properties
        ) marker
        WHERE document_id = d.id AND (marker.properties OR chunk_index = 0)
        ORDER BY marker.properties DESC, chunk_index
        LIMIT 1
    ) c ON true
"""


class ListingRetriever:
    def __init__(self, session_factory: SessionFactory, max_records: int) -> None:
        self._sessions = session_factory
        self._max_records = max_records

    async def retrieve(
        self, question: str, *, filters: RetrievalFilters | None = None, limit: int | None = None,
    ) -> list[RetrievedChunk]:
        where, params = document_filters(filters)
        record_limit = self._max_records if limit is None else min(limit, self._max_records)
        if not params or record_limit <= 0:
            return []
        statement = text(f"""
            SELECT {CHUNK_COLUMNS}
            {AUTHORIZED_DOCUMENTS}
            {_REPRESENTATIVE_CHUNK}
            WHERE {where}
            ORDER BY CASE d.record_state WHEN 'open' THEN 0 WHEN 'completed' THEN 1 ELSE 2 END,
                     d.due_date NULLS LAST, d.title, d.id
            LIMIT :limit
        """)
        return await asyncio.to_thread(
            fetch_chunks, self._sessions, statement, {**params, "limit": record_limit}, "listing",
        )

    async def status_counts(self, filters: RetrievalFilters | None) -> dict[str, int]:
        where, params = document_filters(filters)
        if not params:
            return {}
        statement = text(f"""
            SELECT d.record_status, count(*)
            {AUTHORIZED_DOCUMENTS}
            WHERE {where} AND d.record_status IS NOT NULL
              AND EXISTS (SELECT 1 FROM rag.chunks c WHERE c.document_id = d.id)
            GROUP BY d.record_status
        """)
        return await asyncio.to_thread(self._counts, statement, params)

    def _counts(self, statement: TextClause, params: FilterParams) -> dict[str, int]:
        try:
            with self._sessions() as session:
                return {status: count for status, count in session.execute(statement, params)}
        except SQLAlchemyError:
            raise RetrievalError("Could not count stored records") from None
