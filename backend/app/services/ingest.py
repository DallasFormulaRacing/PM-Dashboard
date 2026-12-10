"""Fetch and prepare one Notion page for the indexer."""

from typing import Protocol

from app.domain.chunks import DocumentChunk
from app.domain.documents import NormalizedDocument
from app.ingestion.chunking import DocumentChunker


class NotionPageReader(Protocol):
    async def fetch_and_normalize_page(self, page_id: str) -> NormalizedDocument: ...


class ChunkPreparationError(RuntimeError):
    """A normalized document could not be chunked."""


async def prepare_notion_page(
    connector: NotionPageReader, chunker: DocumentChunker, page_id: str
) -> tuple[NormalizedDocument, list[DocumentChunk]]:
    document = await connector.fetch_and_normalize_page(page_id)
    try:
        chunks = chunker.chunk_document(document)
    except Exception:  # noqa: BLE001 - chunking failures can include document content.
        raise ChunkPreparationError("Document chunking failed") from None
    return document, chunks
