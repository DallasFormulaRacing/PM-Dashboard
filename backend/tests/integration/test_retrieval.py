"""Exercise retrieval authorization, keyword search, and listings on pgvector."""

import asyncio
from collections.abc import Iterator
from datetime import date

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import Chunk, Document, SourceRegistry
from app.generation.base import FakeLLMProvider
from app.ingestion.embeddings import FakeEmbeddingProvider
from app.retrieval.base import RetrievalFilters
from app.retrieval.dense import DenseRetriever
from app.retrieval.hybrid import HybridRetriever
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.listing import ListingRetriever
from app.retrieval.pipeline import build_retrieval_pipeline
from app.retrieval.router import load_project_catalog
from tests.integration.test_migrations import migrated_database_url  # noqa: F401


def _add_record(
    session: Session, source_id: int, title: str, vector: list[float], *,
    content: str = "CANFD HSEM MPC IT", project: str | None = None,
    data_source_name: str | None = None, due: date | None = None, assignee: str = "Alex Lee",
    state: str = "open", status: str = "active", visibility: str = "shared",
    kind: str = "task", properties: bool = False, embedding_model: str = "fake-embedding",
    has_chunk: bool = True,
) -> None:
    document = Document(
        approved_via_source_id=source_id, title=title, external_id=title,
        source="notion", source_url="https://example.com/record", content_hash="doc",
        status=status, visibility=visibility, ancestor_path=[project] if project else [],
        data_source_id="records", document_metadata={"data_source_name": data_source_name},
        record_state=state, record_status="Done" if state == "completed" else "In progress",
        document_kind=kind, due_date=due, assignee_names=[assignee],
    )
    session.add(document)
    if not has_chunk:
        return
    session.flush()
    chunks = [Chunk(
        document_id=document.id, chunk_index=0, content=content, embedding=vector,
        content_hash="body", token_count=5, embedding_model=embedding_model, embedding_version="v1",
        embedding_input_hash="body-input",
    )]
    if properties:
        chunks.append(Chunk(
            document_id=document.id, chunk_index=1, content="Representative property evidence",
            embedding=vector, content_hash="props", token_count=5, embedding_model=embedding_model,
            embedding_version="v1", embedding_input_hash="props-input",
            heading_path=["Body"], references=[{"section_reference": "notion:properties"}],
        ))
    session.add_all(chunks)


@pytest.fixture(scope="module")
def sessions(migrated_database_url: str) -> Iterator[sessionmaker[Session]]:  # noqa: F811
    engine = create_engine(migrated_database_url, hide_parameters=True)
    factory = sessionmaker(engine)
    embedder = FakeEmbeddingProvider()
    exact = asyncio.run(embedder.embed_query("CANFD"))
    near = asyncio.run(embedder.embed_query("CANFD HSEM"))
    far = asyncio.run(embedder.embed_query("unrelated"))
    try:
        with factory.begin() as session:
            approved = SourceRegistry(source="notion", external_id="allow", source_type="page")
            disabled = SourceRegistry(
                source="notion", external_id="off", source_type="page", is_enabled=False,
            )
            restricted = SourceRegistry(
                source="notion", external_id="private", source_type="page", visibility="restricted",
            )
            session.add_all([approved, disabled, restricted])
            session.flush()
            for title, status, visibility, source_id in [
                ("Stale", "stale", "shared", approved.id),
                ("Deleted", "deleted", "shared", approved.id),
                ("Restricted", "active", "restricted", approved.id),
                ("Disabled", "active", "shared", disabled.id),
            ]:
                _add_record(
                    session, source_id, title, exact, project="Signals",
                    data_source_name=title, status=status, visibility=visibility,
                    content="CANFD CANFD CANFD CANFD", due=date(2026, 12, 1),
                )
            _add_record(
                session, restricted.id, "Shared under a private source", exact,
                project="Private Registry Project", data_source_name="Signals",
                content="CANFD CANFD CANFD CANFD", due=date(2026, 12, 1),
            )
            _add_record(session, approved.id, "Authorized", near, project="Signals")
            _add_record(session, approved.id, "Secondary", far, project="Signals", content="Other")
            _add_record(
                session, approved.id, "Chunkless", far, project="Signals", has_chunk=False,
            )
            _add_record(
                session, approved.id, "Incompatible", exact, project="Model check",
                embedding_model="other-model",
            )
            _add_record(session, approved.id, "Compatible", near, project="Model check")
            for title, content in [
                ("First notes", "CANFD CANFD"),
                ("Second notes", "HSEM"),
                ("Stopwords only", "Where are the"),
            ]:
                _add_record(
                    session, approved.id, title, far, project="Recall test", content=content,
                )
            _add_record(
                session, approved.id, "Beta", far, data_source_name="Web_Dashboard",
                due=date(2026, 12, 12), properties=True,
            )
            _add_record(
                session, approved.id, "Alpha", far, project="Web_Dashboard",
                due=date(2026, 12, 12),
            )
            _add_record(
                session, approved.id, "Gamma", far, project="Web_Dashboard", assignee="Taylor",
            )
            _add_record(
                session, approved.id, "Done", far, project="Web_Dashboard",
                state="completed", due=date(2026, 12, 1),
            )
            _add_record(session, approved.id, "Wildcard project", far, project="WebXDashboard")
            _add_record(
                session, approved.id, "Guide", far, project="Web_Dashboard", kind="technical_doc",
            )
        yield factory
    finally:
        engine.dispose()


def test_authorization_applies_before_limits(sessions: sessionmaker[Session]) -> None:
    async def run() -> None:
        embedder = FakeEmbeddingProvider()
        dense = DenseRetriever(sessions, embedder)
        keyword = KeywordRetriever(sessions)
        hybrid = HybridRetriever(dense, keyword, rrf_k=60, per_doc_cap=3, top_k=1, candidates=1)
        listing = ListingRetriever(sessions, max_records=1)
        filters = RetrievalFilters(project_terms=["Signals"])
        for retriever in (dense, keyword, hybrid, listing):
            hits = await retriever.retrieve("CANFD", filters=filters, limit=1)
            assert [hit.title for hit in hits] == ["Authorized"]
            assert hits[0].source_url == "https://example.com/record"
        assert embedder.calls == 2
        assert await listing.status_counts(filters) == {"In progress": 2}

    asyncio.run(run())
    with sessions() as session:
        catalog = load_project_catalog(session)
    assert {name for _, _, name in catalog} == {None, "Web_Dashboard"}
    assert "Private Registry Project" not in {name for _, path, _ in catalog for name in path}


@pytest.mark.parametrize("query", ["CANFD", "hsem", "MPC", "IT"])
def test_keyword_identifiers(sessions: sessionmaker[Session], query: str) -> None:
    hits = asyncio.run(KeywordRetriever(sessions).retrieve(
        query, filters=RetrievalFilters(project_terms=["Signals"]),
    ))
    assert [(hit.title, hit.ranks) for hit in hits] == [("Authorized", {"keyword": 1})]
    assert hits[0].score > 0


def test_dense_ignores_embeddings_from_other_models(sessions: sessionmaker[Session]) -> None:
    dense = DenseRetriever(sessions, FakeEmbeddingProvider())
    hits = asyncio.run(dense.retrieve(
        "CANFD", filters=RetrievalFilters(project_terms=["Model check"]), limit=2,
    ))
    assert [hit.title for hit in hits] == ["Compatible"]


def test_search_strips_control_characters(sessions: sessionmaker[Session]) -> None:
    class CheckingEmbedder(FakeEmbeddingProvider):
        async def embed_query(self, question: str) -> list[float]:
            assert question == "CANFD\n\t"
            return await super().embed_query(question)

    async def run() -> None:
        filters = RetrievalFilters(project_terms=["Signals"])
        for retriever in (DenseRetriever(sessions, CheckingEmbedder()), KeywordRetriever(sessions)):
            hits = await retriever.retrieve("CA\x00N\x1fFD\r\n\t", filters=filters, limit=1)
            assert [hit.title for hit in hits] == ["Authorized"]

    asyncio.run(run())


def test_keyword_fallback_matches_distributed_terms_without_stopwords(
    sessions: sessionmaker[Session],
) -> None:
    hits = asyncio.run(KeywordRetriever(sessions).retrieve(
        "Where are the CANFD and HSEM wiring notes?",
        filters=RetrievalFilters(project_terms=["Recall test"]),
    ))
    assert [hit.title for hit in hits] == ["First notes", "Second notes"]
    assert hits[0].score > hits[1].score > 0


def test_pipeline_loads_current_catalog_and_dispatches(sessions: sessionmaker[Session]) -> None:
    llm = FakeLLMProvider([
        {"mode": "listing", "project_terms": ["Signals", "Private Registry Project"]},
        {"mode": "lookup", "project_terms": ["Updated Signals"]},
    ])
    settings = Settings(
        _env_file=None, RETRIEVAL_MODE="hybrid_listing", LISTING_MAX_RECORDS=1, RETRIEVAL_TOP_K=2,
        RETRIEVAL_CANDIDATES=1,
    )
    pipeline = build_retrieval_pipeline(
        settings, session_factory=sessions, embedder=FakeEmbeddingProvider(), llm=llm,
    )

    async def run() -> None:
        decision = await pipeline.route("List Signals")
        assert decision.filters.project_terms == ["Signals"]
        assert "Private Registry Project" not in llm.calls[0][1]
        assert await pipeline.status_counts(decision.filters) == {"In progress": 2}

        default = await pipeline.retrieve("CANFD", decision)
        assert [(hit.title, hit.ranks) for hit in default] == [("Authorized", {"listing": 1})]
        overridden = await pipeline.retrieve("CANFD", decision, mode="dense")
        assert [(hit.title, hit.ranks) for hit in overridden] == [("Authorized", {"dense": 1})]

        record = update(Document).where(Document.external_id == "Authorized")
        with sessions.begin() as session:
            session.execute(record.values(ancestor_path=["Updated Signals"]))
        try:
            refreshed = await pipeline.route("CANFD in Updated Signals")
            assert refreshed.filters.project_terms == ["Updated Signals"]
        finally:
            with sessions.begin() as session:
                session.execute(record.values(ancestor_path=["Signals"]))

    asyncio.run(run())


def test_listing_filters_order_and_representative_chunk(sessions: sessionmaker[Session]) -> None:
    async def run() -> None:
        listing = ListingRetriever(sessions, max_records=10)
        filters = RetrievalFilters(
            project_terms=["web_dashboard"], data_source_ids=["records"], document_kinds=["task"],
        )
        hits = await listing.retrieve("", filters=filters)
        assert [hit.title for hit in hits] == ["Alpha", "Beta", "Gamma", "Done"]
        assert hits[0].content == "CANFD HSEM MPC IT"
        assert hits[1].content == "Representative property evidence"
        assert hits[1].ranks == {"listing": 2}

        open_filters = filters.model_copy(update={
            "record_states": ["open"], "assignee": "alex",
            "due_after": date(2026, 12, 11), "due_before": date(2026, 12, 12),
        })
        open_hits = await listing.retrieve("", filters=open_filters)
        assert [hit.title for hit in open_hits] == ["Alpha", "Beta"]
        completed = filters.model_copy(update={"record_states": ["completed"]})
        assert [hit.title for hit in await listing.retrieve("", filters=completed)] == ["Done"]
        assert not await listing.retrieve("", filters=filters.model_copy(update={"assignee": "%"}))
        assert not await listing.retrieve("", filters=filters.model_copy(update={
            "data_source_ids": ["missing"],
        }))

        capped = ListingRetriever(sessions, max_records=1)
        assert len(await capped.retrieve("", filters=filters, limit=3)) == 1
        assert await capped.status_counts(filters) == {"In progress": 3, "Done": 1}

    asyncio.run(run())


@pytest.mark.parametrize("filters", [None, RetrievalFilters(), RetrievalFilters(assignee=" ")])
def test_listing_requires_filters(filters: RetrievalFilters | None) -> None:
    def no_session() -> Session:
        raise AssertionError("Unfiltered listing must not query the database")

    listing = ListingRetriever(no_session, max_records=10)
    assert asyncio.run(listing.retrieve("", filters=filters)) == []
    assert asyncio.run(listing.status_counts(filters)) == {}
