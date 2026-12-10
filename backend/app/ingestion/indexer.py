"""Atomic and idempotent document indexing."""

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.db.models import Document, SourceRegistry
from app.db.repositories import chunks as chunk_repository
from app.db.repositories import documents
from app.domain.chunks import DocumentChunk
from app.domain.documents import NormalizedDocument
from app.ingestion.embeddings import EmbeddingError, EmbeddingProvider
from app.ingestion.hashing import document_content_hash, embedding_input_hash

SessionFactory = Callable[[], Session]


class IndexingError(RuntimeError):
    """Indexing error safe to report without content or query parameters."""


@dataclass(frozen=True)
class IndexOutcome:
    status: Literal["unchanged", "indexed", "skipped"]
    embedded: int = 0
    reused: int = 0


def _is_unchanged(
    existing: Document | None, content_hash: str, approved_via_source_id: int
) -> bool:
    return (
        existing is not None
        and existing.status == "active"
        and existing.content_hash == content_hash
        and existing.approved_via_source_id == approved_via_source_id
    )


def _chunk_row(
    chunk: DocumentChunk, key: str, vector: list[float], model: str, dimensions: int
) -> dict[str, Any]:
    first = chunk.references[0]
    return {
        "chunk_index": chunk.chunk_index,
        "content": chunk.content,
        "embedding": vector,
        "heading_path": first.heading_path,
        "page_number": first.page_number,
        "section_reference": first.section_reference,
        "references": [reference.model_dump(mode="json") for reference in chunk.references],
        "token_count": chunk.token_count,
        "content_hash": chunk.content_hash,
        "embedding_model": model,
        "embedding_version": f"{model}@{dimensions}",
        "embedding_input_hash": key,
    }


async def _embed_missing(
    embedder: EmbeddingProvider, missing: dict[str, DocumentChunk], dimensions: int
) -> dict[str, list[float]]:
    if not missing:
        return {}
    try:
        vectors = await embedder.embed_documents(
            [chunk.content for chunk in missing.values()],
            [chunk.title for chunk in missing.values()],
        )
        valid = len(vectors) == len(missing) and all(
            len(vector) == dimensions and all(math.isfinite(value) for value in vector)
            for vector in vectors
        )
    except Exception:  # noqa: BLE001 - provider errors can include request content.
        raise EmbeddingError("Document embedding failed") from None
    if not valid:
        raise EmbeddingError("Embedding provider returned invalid document vectors")
    return dict(zip(missing, vectors, strict=True))


async def index_document(
    session_factory: SessionFactory,
    embedder: EmbeddingProvider,
    document: NormalizedDocument,
    chunks: Sequence[DocumentChunk],
    approved_via_source_id: int,
) -> IndexOutcome:
    if not chunks or document.metadata.get("document_kind") == "hub":
        try:
            with session_factory() as session, session.begin():
                documents.lock_document(session, document.source, document.external_id)
                documents.mark_status(
                    session, document.source, document.external_id, "stale", active_only=True
                )
        except SQLAlchemyError:
            raise IndexingError("Document persistence failed") from None
        return IndexOutcome("skipped")
    version = chunks[0].chunking_version
    if any(
        chunk.source != document.source
        or chunk.external_id != document.external_id
        or chunk.chunking_version != version
        or not chunk.references
        for chunk in chunks
    ):
        raise IndexingError("Inconsistent document chunks")

    model, dimensions = embedder.model, embedder.dimensions
    try:
        content_hash = document_content_hash(document, chunks, version, model, dimensions)
        keys = [
            embedding_input_hash(chunk.content, chunk.title, model, dimensions) for chunk in chunks
        ]
    except (ValueError, TypeError):
        raise IndexingError("Invalid document or chunk data") from None

    try:
        with session_factory() as session:
            existing = documents.get_document(session, document.source, document.external_id)
            if _is_unchanged(existing, content_hash, approved_via_source_id):
                return IndexOutcome("unchanged")
            vectors = chunk_repository.existing_embeddings(session, set(keys), model, dimensions)

        missing = {
            key: chunk for key, chunk in zip(keys, chunks, strict=True) if key not in vectors
        }
        vectors.update(await _embed_missing(embedder, missing, dimensions))
        rows = [
            _chunk_row(chunk, key, vectors[key], model, dimensions)
            for key, chunk in zip(keys, chunks, strict=True)
        ]

        with session_factory() as session, session.begin():
            documents.lock_document(session, document.source, document.external_id)
            existing = documents.get_document(session, document.source, document.external_id)
            if _is_unchanged(existing, content_hash, approved_via_source_id):
                # Another writer indexed this version while the provider was running.
                return IndexOutcome("unchanged", embedded=len(missing))
            visibility = session.scalar(
                select(SourceRegistry.visibility)
                .where(
                    SourceRegistry.id == approved_via_source_id,
                    SourceRegistry.source == document.source,
                    SourceRegistry.is_enabled.is_(True),
                )
                .with_for_update(read=True)
            )
            if visibility is None:
                raise IndexingError("Document approval is unavailable")
            document_id = documents.upsert_document(
                session, document, approved_via_source_id, content_hash, version, model, visibility
            )
            chunk_repository.replace_chunks(session, document_id, rows)
    except SQLAlchemyError:
        raise IndexingError("Document persistence failed") from None

    return IndexOutcome("indexed", embedded=len(missing), reused=len(chunks) - len(missing))
