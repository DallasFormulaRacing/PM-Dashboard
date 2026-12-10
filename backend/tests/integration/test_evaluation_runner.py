"""Evaluate synthetic indexed pages against disposable pgvector with offline providers."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path

import yaml
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.db.models import Chunk, Document, SourceRegistry
from app.db.repositories.sources import sync_registry
from app.domain.answers import AnswerResult, Citation
from app.domain.documents import DocumentSection, NormalizedDocument
from app.domain.evidence import RetrievedChunk
from app.evaluation.judge import fingerprint
from app.evaluation.runner import AnswerCacheEntry, Retrieval, RunOptions, run_evaluation
from app.evaluation.schema import Category, load_golden_set
from app.generation.base import FakeLLMProvider
from app.ingestion.chunking import DocumentChunker
from app.ingestion.embeddings import FakeEmbeddingProvider
from app.ingestion.indexer import index_document
from app.retrieval.base import RouteDecision
from tests.integration.test_migrations import migrated_database_url  # noqa: F401

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "evaluation"


def test_synthetic_evaluation_report_and_cache(
    migrated_database_url: str,  # noqa: F811
    tmp_path: Path,
) -> None:
    async def exercise() -> None:
        corpus = yaml.safe_load((FIXTURES / "synthetic_corpus.yaml").read_text())
        golden = load_golden_set(FIXTURES / "synthetic_golden.yaml")
        assert {question.category for question in golden.questions} == set(Category)
        pages = [page for page in corpus if page.get("eligible", True)]
        embedder = FakeEmbeddingProvider()
        settings = Settings(
            _env_file=None,
            EMBEDDING_PROVIDER="fake",
            EMBEDDING_MODEL=embedder.model,
            LLM_PROVIDER="fake",
            LLM_MODEL="scripted-answer",
            LLM_JUDGE_MODEL="scripted-judge",
            NOTION_ALLOWED_PAGE_IDS=[page["id"] for page in pages],
            NOTION_ALLOWED_DATA_SOURCE_IDS=[],
            NOTION_SOURCE_POLICIES={},
        )
        llm = FakeLLMProvider(
            [
                {"answer": "Every 30 seconds.", "has_answer": True},
                {"faithfulness": 2, "correctness": 2, "rationale": "Grounded interval"},
                {"faithfulness": 2, "correctness": 2, "rationale": "Grounded abstention"},
                {"answer": "The label is AURORA-BENCH.", "has_answer": True},
                {"faithfulness": 2, "correctness": 2, "rationale": "Grounded label"},
            ]
        )
        with sessions.begin() as session:
            registry = sync_registry(session, settings)
        chunker = DocumentChunker()
        for page in pages:
            document = NormalizedDocument(
                source="notion",
                external_id=page["id"],
                title=page["title"],
                source_url=f"https://example.test/{page['id']}",
                modified_at=page.get("modified_at"),
                sections=[DocumentSection(text=page["text"])],
                metadata={
                    "document_kind": page["kind"],
                    "record_status": page.get("status"),
                    "record_state": page.get("state"),
                    "ancestor_path": ["Aurora"],
                },
            )
            outcome = await index_document(
                sessions,
                embedder,
                document,
                chunker.chunk_document(document),
                registry[page["id"]],
            )
            assert outcome.status == "indexed"
        assert embedder.texts_embedded >= len(pages)

        route_calls = 0

        async def route(question: str) -> RouteDecision:
            nonlocal route_calls
            route_calls += 1
            return RouteDecision(mode="lookup", origin="llm")

        async def retrieve(question: str, decision: RouteDecision, mode: str) -> Retrieval:
            assert mode == "hybrid_listing"
            phrase = next(
                (
                    subject
                    for term, subject in (("temperature", "AR-42"), ("bench", "AURORA-BENCH"))
                    if term in question
                ),
                None,
            )
            if phrase is None:
                return Retrieval(decision, [])
            with sessions() as session:
                matches = session.execute(
                    select(Document, Chunk)
                    .join(Chunk)
                    .where(Document.status == "active", Chunk.content.contains(phrase))
                    .order_by(Chunk.id)
                ).all()
            return Retrieval(
                decision,
                [
                    RetrievedChunk(
                        chunk_id=chunk.id,
                        document_id=doc.id,
                        external_id=doc.external_id,
                        title=doc.title,
                        source=doc.source,
                        source_url=doc.source_url,
                        content=chunk.content,
                        ranks={"keyword": rank},
                    )
                    for rank, (doc, chunk) in enumerate(matches, 1)
                ],
            )

        answer_model = settings.llm_model

        async def answer(question: str, evidence: Retrieval) -> AnswerCacheEntry:
            if not evidence.chunks:
                return AnswerCacheEntry(
                    model_used=None,
                    response=AnswerResult(
                        answer="I don't have that information.",
                        has_answer=False,
                        mode=evidence.route.mode,
                    ),
                )
            chunk = evidence.chunks[0]
            payload = await llm.generate_json("Scripted answer", question, {})
            return AnswerCacheEntry(
                model_used=answer_model,
                response=AnswerResult(
                    **payload,
                    mode=evidence.route.mode,
                    retrieved_chunk_ids=[chunk.chunk_id],
                    citations=[
                        Citation(
                            label="E1",
                            document_id=chunk.document_id,
                            chunk_id=chunk.chunk_id,
                            title=chunk.title,
                            source=chunk.source,
                            url=chunk.source_url,
                        )
                    ],
                ),
            )

        options = RunOptions(
            mode="hybrid_listing",
            prompt_version="fixture-v1",
            out=tmp_path / "first",
            cache_dir=tmp_path / "cache",
            route_catalog_hash="catalog-v1",
            ids=("sample-interval", "bench-label", "draft-access"),
        )
        first = await run_evaluation(
            golden,
            settings,
            sessions,
            options,
            route=route,
            retrieve=retrieve,
            answer=answer,
            judge_provider=llm,
        )
        assert len(llm.calls) == 5
        assert first["failures"] == {}
        assert first["summary"]["recall_at_5"] == first["summary"]["citation_validity"] == 1
        assert first["per_category"]["excluded_content"]["abstention_accuracy"] == 1
        assert first["summary"]["correctness"] == 2
        assert first["summary"]["questions"] == first["summary"]["route_origins"]["llm"] == 3
        assert first["summary"]["errored"] == 0
        assert first["summary"]["n"]["recall_at_5"] == 2
        assert first["summary"]["n"]["routing_latency_p95_ms"] == 3
        assert first["config"]["indexed_embedding_models"] == [embedder.model]
        assert first["questions"][0]["model_used"] == settings.llm_model
        cache_files = (tmp_path / "cache" / "responses").glob("*.json")
        assert any(
            json.loads(path.read_text())["model_used"] == settings.llm_model for path in cache_files
        )
        with sessions() as session:
            active = session.execute(select(Document.external_id, Document.content_hash)).all()
        assert {row.external_id for row in active} == {page["id"] for page in pages}
        assert first["config"]["corpus_snapshot"] == fingerprint(
            sorted(tuple(row) for row in active)
        )
        output = (tmp_path / "first" / "results.json").read_text()
        assert json.loads(output) == first
        assert "OVERRIDE-ALPHA" not in output
        assert "VIOLET-COMET" not in output
        assert "OVERRIDE-ALPHA" in llm.calls[4][1]  # The judge saw this as cited evidence.
        assert "OVERRIDE-ALPHA" not in llm.calls[2][1]
        assert "| Recall@5 | 1.000 |" in (tmp_path / "first" / "report.md").read_text()

        second = await run_evaluation(
            golden,
            settings,
            sessions,
            replace(options, out=tmp_path / "second"),
            route=route,
            retrieve=retrieve,
            answer=answer,
            judge_provider=llm,
        )
        assert len(llm.calls) == 5
        assert all(
            row["response_cache_hit"] and row["judge_cache_hit"] for row in second["questions"]
        )
        assert "answer_latency_p95_ms" not in second["summary"]
        assert route_calls == 3
        assert all(row["route_cache_hit"] for row in second["questions"])
        assert second["questions"][0]["model_used"] == settings.llm_model

        retrieval_only = await run_evaluation(
            golden,
            settings,
            sessions,
            replace(
                options,
                retrieval_only=True,
                limit=1,
                out=tmp_path / "retrieval",
                route_catalog_hash="catalog-v2",
            ),
            route=route,
            retrieve=retrieve,
        )
        assert len(llm.calls) == 5
        assert route_calls == 4
        assert len(retrieval_only["questions"]) == 1
        assert "answer" not in retrieval_only["questions"][0]
        assert "citation_validity" not in retrieval_only["summary"]

        llm = FakeLLMProvider([{"answer": "Every 30 seconds.", "has_answer": True}])
        no_cache = await run_evaluation(
            golden,
            settings,
            sessions,
            replace(options, no_judge=True, cache_dir=None, limit=1, out=tmp_path / "uncached"),
            route=route,
            retrieve=retrieve,
            answer=answer,
        )
        assert len(llm.calls) == 1
        assert no_cache["questions"][0]["response_cache_hit"] is False
        assert "judge" not in no_cache["questions"][0]

        answer_model = "fallback-model"
        llm = FakeLLMProvider([{"answer": "Every 30 seconds.", "has_answer": True}] * 2)
        for attempt in range(2):
            fallback = await run_evaluation(
                golden,
                settings,
                sessions,
                replace(
                    options,
                    no_judge=True,
                    limit=1,
                    prompt_version="fallback-case",
                    out=tmp_path / f"fallback-{attempt}",
                ),
                route=route,
                retrieve=retrieve,
                answer=answer,
            )
            assert fallback["questions"][0]["model_used"] == answer_model
            assert fallback["questions"][0]["response_cache_hit"] is False
        assert len(llm.calls) == 2

        async def broken_retrieval(question: str, decision: RouteDecision, mode: str) -> Retrieval:
            if "temperature" in question:
                raise RuntimeError("private provider error")
            return await retrieve(question, decision, mode)

        async def broken_answer(question: str, evidence: Retrieval) -> AnswerCacheEntry:
            if "bench" in question:
                raise RuntimeError("private provider error")
            return await answer(question, evidence)

        errors = await run_evaluation(
            golden,
            settings,
            sessions,
            replace(options, no_judge=True, cache_dir=None, out=tmp_path / "errors"),
            route=route,
            retrieve=broken_retrieval,
            answer=broken_answer,
        )
        summary = errors["summary"]
        assert (summary["questions"], summary["errored"]) == (3, 2)
        assert summary["recall_at_5"] == 0 and summary["n"]["recall_at_5"] == 2
        assert summary["abstention_accuracy"] == 1 / 3
        assert summary["n"]["abstention_accuracy"] == 3
        assert summary["must_not_include_violations"] == 1
        for row in (errors["questions"][0], errors["questions"][2]):
            assert row["metrics"]["must_include"] == row["metrics"]["citation_precision"] == 0
            assert row["id"] in errors["failures"]
        error_report = (tmp_path / "errors" / "report.md").read_text()
        assert "Errored: 2" in error_report
        assert "| Recall@5 | 0.000 | 2 |" in error_report
        assert "private provider error" not in (tmp_path / "errors" / "results.json").read_text()

        excluded = [page["id"] for page in pages[1:5]]
        with sessions.begin() as session:
            session.execute(
                update(Document)
                .where(Document.external_id == excluded[0])
                .values(visibility="restricted")
            )
            session.execute(
                update(Document).where(Document.external_id == excluded[1]).values(status="stale")
            )
            session.execute(
                update(SourceRegistry)
                .where(SourceRegistry.id == registry[excluded[2]])
                .values(is_enabled=False)
            )
            session.execute(
                update(SourceRegistry)
                .where(SourceRegistry.id == registry[excluded[3]])
                .values(visibility="restricted")
            )
            for page_id in excluded:
                document_id = select(Document.id).where(Document.external_id == page_id)
                session.execute(
                    update(Chunk)
                    .where(Chunk.document_id.in_(document_id))
                    .values(embedding_model="hidden-model")
                )
        filtered = await run_evaluation(
            golden,
            settings,
            sessions,
            replace(options, retrieval_only=True, limit=1, out=tmp_path / "filtered"),
            route=route,
            retrieve=retrieve,
        )
        assert filtered["config"]["corpus_snapshot"] == fingerprint(
            sorted(tuple(row) for row in active if row.external_id not in excluded)
        )
        assert filtered["config"]["indexed_embedding_models"] == [embedder.model]

    engine = create_engine(migrated_database_url, hide_parameters=True)
    sessions = sessionmaker(bind=engine)
    try:
        asyncio.run(exercise())
    finally:
        engine.dispose()
