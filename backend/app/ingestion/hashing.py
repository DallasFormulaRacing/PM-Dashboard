"""Deterministic hashes of normalized content and exact embedding inputs."""

import hashlib
import json
from collections.abc import Sequence

from app.domain.chunks import DocumentChunk
from app.domain.documents import NormalizedDocument

DOCUMENT_PROJECTION_VERSION = "doc-projection-v1"


def _json_hash(value: object) -> str:
    canonical = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def embedding_input_hash(text: str, title: str | None, model: str, dimensions: int) -> str:
    return _json_hash({"text": text, "title": title, "model": model, "dimensions": dimensions})


def document_content_hash(
    document: NormalizedDocument,
    chunks: Sequence[DocumentChunk],
    chunking_version: str,
    embedding_model: str,
    dimensions: int,
) -> str:
    return _json_hash({
        "document": document.model_dump(mode="json"),
        "document_projection_version": DOCUMENT_PROJECTION_VERSION,
        "chunks": [
            chunk.model_dump(mode="json")
            for chunk in sorted(chunks, key=lambda chunk: chunk.chunk_index)
        ],
        "chunking_version": chunking_version,
        "embedding_model": embedding_model,
        "dimensions": dimensions,
    })
