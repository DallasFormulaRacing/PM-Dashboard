"""Hash stability and sensitivity to the persisted metadata and embedding input."""

import hashlib
import json

from app.domain.chunks import ChunkReference, DocumentChunk
from app.domain.documents import DocumentSection, NormalizedDocument
from app.ingestion.hashing import document_content_hash, embedding_input_hash


def test_embedding_input_hash_uses_canonical_json_and_all_inputs() -> None:
    values = {"text": "Café", "title": "Example", "model": "test-model", "dimensions": 1536}
    canonical = json.dumps(values, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    baseline = embedding_input_hash("Café", "Example", "test-model", 1536)
    assert baseline == hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    assert baseline != embedding_input_hash("Cafe", "Example", "test-model", 1536)
    assert baseline != embedding_input_hash("Café", None, "test-model", 1536)
    assert baseline != embedding_input_hash("Café", "Example", "new-model", 1536)
    assert baseline != embedding_input_hash("Café", "Example", "test-model", 768)


def test_document_hash_is_ordered_by_chunk_index_and_tracks_persisted_fields() -> None:
    document = NormalizedDocument(
        source="notion", external_id="test-page", title="Example",
        sections=[DocumentSection(text="Content")],
        metadata={"record_status": "Done", "properties": {"a": 1, "b": 2}},
    )
    chunk = DocumentChunk(
        source="notion", external_id=document.external_id, title=document.title, source_url=None,
        chunk_index=0, content="Content", token_count=1, content_hash="a" * 64,
        references=[ChunkReference(section_index=0)],
        tokenizer="test", chunking_version="v1",
    )
    other = chunk.model_copy(update={"chunk_index": 1})
    reordered_metadata = document.model_copy(
        update={"metadata": {"properties": {"b": 2, "a": 1}, "record_status": "Done"}}
    )
    edited_metadata = document.model_copy(update={"metadata": {"record_status": "Open"}})
    changed_reference = chunk.model_copy(
        update={"references": [ChunkReference(section_index=0, heading_path=["New heading"])]}
    )

    baseline = document_content_hash(document, [chunk, other], "v1", "test", 1536)
    assert baseline == document_content_hash(reordered_metadata, [other, chunk], "v1", "test", 1536)
    assert baseline != document_content_hash(edited_metadata, [chunk, other], "v1", "test", 1536)
    assert baseline != document_content_hash(
        document, [changed_reference, other], "v1", "test", 1536
    )
    assert baseline != document_content_hash(document, [chunk, other], "v2", "test", 1536)
    assert baseline != document_content_hash(document, [chunk, other], "v1", "test2", 1536)
    assert baseline != document_content_hash(document, [chunk, other], "v1", "test", 768)
