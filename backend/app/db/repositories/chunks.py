"""Document chunk and vector persistence."""

from collections.abc import Collection, Sequence
from typing import Any

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from app.db.models import Chunk


def existing_embeddings(
    session: Session, hashes: Collection[str], model: str, dimensions: int
) -> dict[str, list[float]]:
    if not hashes:
        return {}
    statement = (
        select(Chunk.embedding_input_hash, Chunk.embedding)
        .where(
            Chunk.embedding_input_hash.in_(hashes),
            Chunk.embedding_model == model,
            func.vector_dims(Chunk.embedding) == dimensions,
        )
        .distinct(Chunk.embedding_input_hash)
        .order_by(Chunk.embedding_input_hash, Chunk.id)
    )
    return {input_hash: vector for input_hash, vector in session.execute(statement)}


def replace_chunks(
    session: Session, document_id: int, rows: Sequence[dict[str, Any]]
) -> None:
    session.execute(delete(Chunk).where(Chunk.document_id == document_id))
    session.execute(insert(Chunk), [dict(row, document_id=document_id) for row in rows])
