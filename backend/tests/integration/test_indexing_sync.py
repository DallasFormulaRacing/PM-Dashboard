"""Index and reconcile synthetic Notion pages against migrated pgvector."""

import asyncio
import hashlib
from collections.abc import Iterator, Sequence
from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.connectors.notion import (
    NotionAPIError,
    NotionIncompleteQueryError,
    NotionRecordExcludedError,
    NotionResponseError,
    NotionTransportError,
)
from app.db.models import Chunk, Document, SourceRegistry, SyncRun
from app.db.repositories.chunks import existing_embeddings
from app.db.repositories.documents import get_document, list_active_documents
from app.db.repositories.sources import sync_registry
from app.domain.chunks import ChunkReference, DocumentChunk
from app.domain.documents import DocumentSection, NormalizedDocument
from app.ingestion import hashing
from app.ingestion.embeddings import EmbeddingError, EmbeddingProvider
from app.ingestion.indexer import IndexingError, IndexOutcome, index_document
from app.services.sync import sync_notion
from tests.integration.test_migrations import migrated_database_url  # noqa: F401 - fixture


class DeterministicEmbedder:
    model = "test-model"
    dimensions = 1536

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[str, ...], tuple[str | None, ...]]] = []
        self.fail = False

    async def embed_documents(
        self, texts: Sequence[str], titles: Sequence[str | None] | None = None
    ) -> list[list[float]]:
        self.calls.append((tuple(texts), tuple(titles or ())))
        vectors = []
        for text in texts:
            vectors.append(await self.embed_query(text))
            if self.fail:
                raise RuntimeError("Synthetic provider error containing document text")
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        index = int(hashlib.sha256(text.encode()).hexdigest(), 16) % self.dimensions
        vector = [0.0] * self.dimensions
        vector[index] = 1.0
        return vector


class FakeNotion:
    def __init__(
        self,
        pages: dict[str, NormalizedDocument | Exception],
        listings: dict[str, list[str] | Exception],
    ) -> None:
        self.pages = pages
        self.listings = listings
        self.fetched: list[str] = []

    async def list_notion_pages(self, data_source_id: str) -> list[dict[str, str]]:
        result = self.listings[data_source_id]
        if isinstance(result, Exception):
            raise result
        return [{"id": page_id} for page_id in result]

    async def fetch_and_normalize_page(self, page_id: str) -> NormalizedDocument:
        self.fetched.append(page_id)
        result = self.pages[page_id]
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def sessions(migrated_database_url: str) -> Iterator[sessionmaker[Session]]:  # noqa: F811
    engine = create_engine(migrated_database_url, hide_parameters=True)
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _settings(pages: list[str], data_sources: list[str]) -> Settings:
    return Settings(
        _env_file=None, NOTION_ALLOWED_PAGE_IDS=pages, NOTION_ALLOWED_DATA_SOURCE_IDS=data_sources,
        NOTION_SOURCE_POLICIES={},
    )


def _document(page_id: str, data_source_id: str | None = None) -> NormalizedDocument:
    return NormalizedDocument(
        source="notion",
        external_id=page_id,
        title="Synthetic record",
        source_url="https://example.com/synthetic-notion",
        modified_at=datetime(2026, 12, 1, tzinfo=UTC),
        sections=[DocumentSection(text="Synthetic body")],
        metadata={
            "document_kind": "task",
            "record_status": "In Progress",
            "record_state": "open",
            "data_source_id": data_source_id,
            "ancestor_path": ["Engineering", "Testing"],
            "extraction_warnings": ["synthetic"],
            "properties": {
                "due_date": {"start": "2026-12-20T15:00:00-06:00", "end": None},
                "assignees": [{"id": "synthetic-user", "name": "Example Name"}],
            },
        },
    )


def _chunk(document: NormalizedDocument, index: int, text: str) -> DocumentChunk:
    return DocumentChunk(
        source="notion",
        external_id=document.external_id,
        title=document.title,
        source_url=document.source_url,
        chunk_index=index,
        content=text,
        token_count=3,
        content_hash=hashlib.sha256(text.encode()).hexdigest(),
        references=[
            ChunkReference(
                section_index=0, heading_path=["Sample"], page_number=1, section_reference="intro"
            ),
            ChunkReference(section_index=1),
        ],
        tokenizer="test",
        chunking_version="test-v1",
    )


def _stored_version(
    sessions: sessionmaker[Session], external_id: str
) -> tuple[int, str, str, str, list[tuple[int, str]]]:
    with sessions() as session:
        document = get_document(session, "notion", external_id)
        assert document is not None
        rows = session.execute(
            select(Chunk.id, Chunk.content)
            .where(Chunk.document_id == document.id)
            .order_by(Chunk.chunk_index)
        )
        return document.id, document.title, document.status, document.content_hash, [
            (row.id, row.content) for row in rows
        ]


def test_index_idempotence_reuse_and_atomic_rollback(sessions: sessionmaker[Session]) -> None:
    page_id = str(uuid4())
    settings = _settings([page_id], [])
    with sessions.begin() as session:
        registry_id = sync_registry(session, settings)[page_id]
    document = _document(page_id)
    chunks = [_chunk(document, 0, "First synthetic chunk"), _chunk(document, 1, "Second chunk")]
    fake = DeterministicEmbedder()
    embedder: EmbeddingProvider = fake

    def index(doc: NormalizedDocument, parts: list[DocumentChunk]) -> IndexOutcome:
        return asyncio.run(index_document(sessions, embedder, doc, parts, registry_id))

    assert index(document, chunks) == IndexOutcome("indexed", embedded=2)
    original = _stored_version(sessions, page_id)
    assert index(document, chunks) == IndexOutcome("unchanged")
    assert len(fake.calls) == 1
    assert _stored_version(sessions, page_id) == original

    with sessions() as session:
        saved = get_document(session, "notion", page_id)
        assert saved is not None
        assert saved.last_modified == document.modified_at
        assert saved.document_kind == "task"
        assert saved.record_status == "In Progress"
        assert saved.record_state == "open"
        assert saved.ancestor_path == ["Engineering", "Testing"]
        assert saved.assignee_names == ["Example Name"]
        assert saved.due_date == date(2026, 12, 20)
        assert saved.chunking_version == "test-v1"
        assert saved.embedding_model == "test-model"
        assert saved.document_metadata["extraction_warnings"] == ["synthetic"]
        assert session.scalar(select(func.count()).select_from(Document).where(
            Document.external_id == page_id
        )) == 1
        first = session.scalar(
            select(Chunk).where(Chunk.document_id == saved.id, Chunk.chunk_index == 0)
        )
        assert first is not None
        assert len(first.embedding_input_hash) == 64
        assert first.embedding_version == "test-model@1536"
        assert first.heading_path == ["Sample"]
        assert first.page_number == 1
        assert first.section_reference == "intro"
        assert first.references == [ref.model_dump(mode="json") for ref in chunks[0].references]
        assert not existing_embeddings(session, {first.embedding_input_hash}, "wrong-model", 1536)
        assert not existing_embeddings(session, {first.embedding_input_hash}, "test-model", 768)

    edited = [chunks[0], _chunk(document, 1, "Edited second chunk")]
    assert index(document, edited) == IndexOutcome("indexed", embedded=1, reused=1)
    assert fake.calls[-1] == (("Edited second chunk",), (document.title,))
    saved_version = _stored_version(sessions, page_id)
    assert saved_version[0] == original[0]
    assert [content for _, content in saved_version[-1]] == [chunk.content for chunk in edited]

    fake.fail = True
    with pytest.raises(EmbeddingError, match="Document embedding failed"):
        index(document, [_chunk(document, 0, "Next first"), _chunk(document, 1, "Next second")])
    assert _stored_version(sessions, page_id) == saved_version

    fake.fail = False
    renamed = document.model_copy(update={"title": "Renamed synthetic record"})
    duplicate_indices = [_chunk(renamed, 0, "New first"), _chunk(renamed, 0, "New duplicate")]
    with pytest.raises(IndexingError, match="Document persistence failed"):
        index(renamed, duplicate_indices)
    assert _stored_version(sessions, page_id) == saved_version

    assert index(document, []) == IndexOutcome("skipped")
    assert _stored_version(sessions, page_id) == (
        saved_version[0], saved_version[1], "stale", saved_version[3], saved_version[4]
    )
    call_count = len(fake.calls)
    assert index(document, edited) == IndexOutcome("indexed", reused=2)
    assert len(fake.calls) == call_count
    assert _stored_version(sessions, page_id)[2] == "active"


def test_sync_is_conservative(
    sessions: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    (
        unexpected_source, data_source, incomplete_source, transport_source,
        forbidden_source, deleted_source,
    ) = sorted(str(uuid4()) for _ in range(6))
    data_sources = [
        data_source, incomplete_source, transport_source, forbidden_source, deleted_source,
        unexpected_source,
    ]
    excluded, gone, forbidden, unseen, transport, extraction, incomplete, unavailable, disabled = (
        str(uuid4()) for _ in range(9)
    )
    unauthorized, lost, removed, broken_query = (str(uuid4()) for _ in range(4))
    unexpected, unchanged = sorted(str(uuid4()) for _ in range(2))
    initial = _settings([disabled], data_sources)
    page_sources = {
        excluded: data_source, gone: data_source, forbidden: data_source, unseen: data_source,
        transport: data_source, extraction: data_source, incomplete: incomplete_source,
        unavailable: transport_source, disabled: None,
        unauthorized: data_source, unexpected: data_source, unchanged: data_source,
        lost: forbidden_source, removed: deleted_source, broken_query: unexpected_source,
    }
    pages = {page: _document(page, source) for page, source in page_sources.items()}
    pages[lost] = _document(lost)
    connector = FakeNotion(
        dict(pages),
        {
            source_id: [page for page, parent in page_sources.items() if parent == source_id]
            for source_id in initial.notion_allowed_data_source_ids
        },
    )
    embedder = DeterministicEmbedder()
    first = asyncio.run(sync_notion(connector, sessions, embedder, initial))
    assert first.as_dict()["documents_updated"] == len(pages)
    first_embed_calls = len(embedder.calls)
    unaffected = (transport, extraction, incomplete, unavailable, unexpected, broken_query)
    versions = {page: _stored_version(sessions, page) for page in unaffected}
    with sessions() as session:
        assert {doc.external_id for doc in list_active_documents(
            session, "notion", data_source_id=data_source
        )} == {page for page, source in page_sources.items() if source == data_source}

    connector.fetched.clear()
    connector.listings[data_source] = [
        excluded, gone, forbidden, unauthorized, transport, extraction, unexpected, unchanged,
    ]
    connector.listings[incomplete_source] = NotionIncompleteQueryError("sensitive details")
    connector.listings[transport_source] = NotionTransportError("sensitive details")
    connector.listings[forbidden_source] = NotionAPIError(
        status_code=403, code="forbidden", message="sensitive details"
    )
    connector.listings[deleted_source] = NotionAPIError(
        status_code=404, code="not_found", message="sensitive details"
    )
    connector.listings[unexpected_source] = RuntimeError("sensitive details")
    connector.pages[excluded] = NotionRecordExcludedError(excluded, "sensitive details")
    connector.pages[gone] = NotionAPIError(status_code=404, code="not_found", message="sensitive")
    connector.pages[forbidden] = NotionAPIError(
        status_code=403, code="forbidden", message="sensitive"
    )
    connector.pages[unauthorized] = NotionAPIError(
        status_code=401, code="unauthorized", message="sensitive details"
    )
    connector.pages[transport] = NotionTransportError("sensitive details")
    connector.pages[extraction] = NotionResponseError("sensitive details")
    connector.pages[unexpected] = RuntimeError("sensitive details")
    current = _settings([], data_sources)
    result = asyncio.run(sync_notion(connector, sessions, embedder, current))
    reports = {source.source_id: source for source in result.sources}
    assert reports[data_source].status == "partial"
    assert reports[data_source].documents_seen == 8
    assert reports[data_source].documents_skipped == 5
    assert reports[data_source].documents_failed == 3
    assert reports[data_source].error_categories == (
        "extraction_error", "transport_error", "unexpected_error",
    )
    assert reports[incomplete_source].status == "failed"
    assert reports[incomplete_source].error_categories == ("incomplete_query",)
    assert reports[transport_source].status == "failed"
    assert reports[transport_source].error_categories == ("transport_error",)
    for source_id in (forbidden_source, deleted_source):
        assert reports[source_id].status == "failed"
        assert reports[source_id].error_categories == ("source_access_lost",)
    assert reports[unexpected_source].status == "failed"
    assert reports[unexpected_source].error_categories == ("unexpected_error",)
    assert connector.fetched.index(unexpected) < connector.fetched.index(unchanged)
    assert "sensitive" not in caplog.text + repr(result.as_dict())
    assert len(embedder.calls) == first_embed_calls
    assert {page: _stored_version(sessions, page) for page in unaffected} == versions

    expected = {
        excluded: "stale", gone: "deleted", forbidden: "stale", unseen: "deleted",
        transport: "active", extraction: "active", incomplete: "active", unavailable: "active",
        disabled: "stale",
        unauthorized: "stale", lost: "stale", removed: "deleted", unchanged: "active",
    }
    with sessions() as session:
        for external_id, status in expected.items():
            row = get_document(session, "notion", external_id)
            assert row is not None and row.status == status
            assert row.chunks
        for external_id, report in reports.items():
            runs = list(session.scalars(
                select(SyncRun)
                .join(SourceRegistry, SyncRun.source_registry_id == SourceRegistry.id)
                .where(SourceRegistry.external_id == external_id)
                .order_by(SyncRun.id)
            ))
            assert len(runs) == 2
            assert runs[0].status == "succeeded"
            assert runs[1].status == report.status
            assert runs[1].error_summary == ",".join(report.error_categories)


@pytest.mark.parametrize("old_source_first", [True, False])
def test_page_moves_between_sources_and_refreshes_approval(
    sessions: sessionmaker[Session], old_source_first: bool
) -> None:
    old_source, new_source = sorted([str(uuid4()), str(uuid4())], reverse=not old_source_first)
    page_id = str(uuid4())
    settings = _settings([], [old_source, new_source])
    original_document = _document(page_id, old_source).model_copy(
        update={"sections": [DocumentSection(text=f"Synthetic moving record {page_id}")]}
    )
    connector = FakeNotion(
        {page_id: original_document}, {old_source: [page_id], new_source: []}
    )
    embedder = DeterministicEmbedder()
    first = asyncio.run(sync_notion(connector, sessions, embedder, settings))
    assert first.as_dict()["embedded"] == 1
    original = _stored_version(sessions, page_id)
    call_count = len(embedder.calls)

    connector.pages[page_id] = original_document.model_copy(
        update={"metadata": {**original_document.metadata, "data_source_id": new_source}}
    )
    connector.listings[old_source] = []
    connector.listings[new_source] = [page_id]
    moved = asyncio.run(sync_notion(connector, sessions, embedder, settings))
    assert moved.as_dict()["documents_updated"] == 1
    assert moved.as_dict()["embedded"] == 0
    assert moved.as_dict()["reused"] == 1
    assert len(embedder.calls) == call_count
    with sessions() as session:
        saved = get_document(session, "notion", page_id)
        assert saved is not None and saved.id == original[0] and saved.status == "active"
        assert saved.data_source_id == new_source
        approval = session.get(SourceRegistry, saved.approved_via_source_id)
        assert approval is not None and approval.external_id == new_source
    moved_version = _stored_version(sessions, page_id)

    direct = asyncio.run(sync_notion(
        connector, sessions, embedder, _settings([page_id], [old_source, new_source]),
        only_source_ids=[page_id],
    ))
    assert direct.as_dict()["documents_updated"] == 1
    assert direct.as_dict()["embedded"] == 0
    assert len(embedder.calls) == call_count
    with sessions() as session:
        saved = get_document(session, "notion", page_id)
        assert saved is not None and saved.status == "active"
        assert saved.content_hash == moved_version[3]
        approval = session.get(SourceRegistry, saved.approved_via_source_id)
        assert approval is not None and approval.external_id == page_id


def test_hub_stales_existing_document(sessions: sessionmaker[Session]) -> None:
    page_id = str(uuid4())
    with sessions.begin() as session:
        registry_id = sync_registry(session, _settings([page_id], []))[page_id]
    document = _document(page_id)
    chunk = _chunk(document, 0, "Synthetic hub content")
    embedder = DeterministicEmbedder()
    assert asyncio.run(index_document(sessions, embedder, document, [chunk], registry_id)) == (
        IndexOutcome("indexed", embedded=1)
    )
    hub = document.model_copy(update={"metadata": {"document_kind": "hub"}})
    assert asyncio.run(index_document(sessions, embedder, hub, [chunk], registry_id)) == (
        IndexOutcome("skipped")
    )
    assert _stored_version(sessions, page_id)[2] == "stale"
    assert len(embedder.calls) == 1


@pytest.mark.parametrize(("kind", "expected_due"), [
    ("meeting_note", None), ("task", date(2026, 12, 20)),
])
def test_index_projects_search_metadata(
    sessions: sessionmaker[Session], kind: str, expected_due: date | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page_id = str(uuid4())
    with sessions.begin() as session:
        registry_id = sync_registry(session, _settings([page_id], []))[page_id]
    document = _document(page_id).model_copy(update={"metadata": {
        "document_kind": kind,
        "record_state": "unknown",
        "properties": {"date": {"start": "2026-12-19", "end": "2026-12-20"}},
    }})
    chunks = [_chunk(document, 0, "Synthetic record content")]
    embedder = DeterministicEmbedder()
    original = asyncio.run(index_document(sessions, embedder, document, chunks, registry_id))
    assert original.status == "indexed"
    with sessions() as session:
        saved = get_document(session, "notion", page_id)
        assert saved is not None
        assert saved.record_state is None
        assert saved.due_date == expected_due
        original_hash = saved.content_hash

    call_count = len(embedder.calls)
    monkeypatch.setattr(hashing, "DOCUMENT_PROJECTION_VERSION", "test-next-projection")
    reindexed = asyncio.run(index_document(sessions, embedder, document, chunks, registry_id))
    assert reindexed == IndexOutcome("indexed", reused=1)
    assert len(embedder.calls) == call_count
    assert _stored_version(sessions, page_id)[3] != original_hash


def test_registry_reenables_and_updates_policy(sessions: sessionmaker[Session]) -> None:
    page_id, data_source = str(uuid4()), str(uuid4())
    settings = _settings([page_id.upper()], [data_source])
    settings.notion_source_policies = {
        page_id: Settings(
            _env_file=None,
            NOTION_SOURCE_POLICIES={page_id: {"document_kind": "task", "ancestor_path": ["Team"]}},
        ).notion_source_policies[page_id]
    }
    with sessions.begin() as session:
        initial = sync_registry(session, settings)
    with sessions.begin() as session:
        assert sync_registry(session, _settings([], [data_source])) == {
            data_source: initial[data_source]
        }
    with sessions() as session:
        page = session.get(SourceRegistry, initial[page_id])
        source = session.get(SourceRegistry, initial[data_source])
        assert page is not None and not page.is_enabled and page.source_type == "page"
        assert page.inclusion_policy["ancestor_path"] == ["Team"]
        assert source is not None and source.is_enabled and source.source_type == "data_source"

    with sessions.begin() as session:
        assert sync_registry(session, _settings([page_id], [])) == {page_id: initial[page_id]}
    with sessions() as session:
        page = session.get(SourceRegistry, initial[page_id])
        source = session.get(SourceRegistry, initial[data_source])
        assert page is not None and page.is_enabled and page.inclusion_policy == {}
        assert source is not None and not source.is_enabled
