"""Exercise the HTTP contract and answer log against disposable local pgvector."""

import hashlib
import sys
from collections.abc import Iterator
from types import ModuleType
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.dependencies import get_retrieval
from app.config import Settings
from app.db.models import AnswerLog, Document, SourceRegistry
from app.domain.evidence import RetrievedChunk
from app.generation.base import FakeLLMProvider, LLMError
from app.main import app
from app.retrieval.base import RouteDecision
from app.services.ask import RetrievalError
from tests.integration.test_migrations import migrated_database_url  # noqa: F401
from tests.unit.test_ask_generation import FakeRetrieval

_KEY = "synthetic-admin-key"
_HEADERS = {"X-Admin-Key": _KEY}
_QUESTION = "What is the status?"
_CHUNK = RetrievedChunk(
    chunk_id=7,
    document_id=5,
    external_id="synthetic-record",
    title="Review",
    source="notion",
    source_url="https://example.org/approved",
    content="Record status: scheduled. " + "x" * 400,
    score=0.5,
    ranks={"dense": 1},
)


@pytest.fixture
def client(
    monkeypatch: pytest.MonkeyPatch, migrated_database_url: str,  # noqa: F811
) -> Iterator[TestClient]:
    settings = Settings(
        _env_file=None,
        DATABASE_URL=migrated_database_url,
        EMBEDDING_PROVIDER="fake",
        LLM_PROVIDER="fake",
        ADMIN_API_KEY=_KEY,
        MAX_QUESTION_CHARS=24,
    )
    fake_llm = FakeLLMProvider([{
        "answer": "Scheduled [E1].",
        "has_answer": True,
        "citations": [],
        "unsupported_notes": None,
    }])
    retrieval = FakeRetrieval([_CHUNK], RouteDecision(mode="lookup"))
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    monkeypatch.setattr("app.main.build_llm_provider", lambda _: fake_llm)
    pipeline = ModuleType("app.retrieval.pipeline")
    builder = Mock(return_value=retrieval)
    monkeypatch.setattr(pipeline, "build_retrieval_pipeline", builder, raising=False)
    monkeypatch.setitem(sys.modules, pipeline.__name__, pipeline)
    try:
        with TestClient(app) as test_client:
            assert app.state.retrieval is retrieval
            yield test_client
            resources = app.state.resources
            builder.assert_called_once_with(
                settings, session_factory=resources.session_factory,
                embedder=resources.embedder, llm=resources.llm,
            )
    finally:
        app.dependency_overrides.clear()


def test_health_and_ask_contract(client: TestClient) -> None:
    health = client.get("/health")
    assert health.status_code == 200
    assert health.json().keys() == {"status", "database", "pgvector"}
    assert health.json()["status"] == health.json()["database"] == "ok"
    assert health.json()["pgvector"]

    response = client.post("/ask", json={"question": _QUESTION})
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"answer", "has_answer", "mode", "citations", "latency_ms"}
    assert body["answer"] == "Scheduled [E1]."
    assert body["has_answer"] is True
    assert body["mode"] == "lookup"
    assert body["latency_ms"] >= 0
    assert body["citations"] == [{
        "label": "E1", "document_id": 5, "chunk_id": 7, "title": "Review",
        "source": "notion", "url": _CHUNK.source_url, "heading_path": [],
    }]

    question_hash = hashlib.sha256(_QUESTION.encode()).hexdigest()
    with app.state.resources.session_factory() as session:
        log = session.scalars(
            select(AnswerLog).where(AnswerLog.question_sha256 == question_hash),
        ).one()
        assert log.mode == "lookup"
        assert log.retrieved_chunk_ids == log.cited_chunk_ids == [7]
        assert log.has_answer
        assert log.latency_ms == body["latency_ms"]
        assert log.model == "fake-llm"


@pytest.mark.parametrize("question", ["", " \t\n", "x" * 25, "\ud800", 1])
def test_question_validation_is_redacted(client: TestClient, question: object) -> None:
    if question == "\ud800":
        response = client.post(
            "/ask", content=b'{"question":"\\ud800"}',
            headers={"content-type": "application/json"},
        )
    else:
        response = client.post("/ask", json={"question": question})
    assert response.status_code == 422
    assert set(response.json()) == {"detail"}
    assert "x" * 25 not in response.text


def test_question_body_is_bounded(client: TestClient) -> None:
    response = client.post(
        "/ask",
        content=iter((b'{"question":"', b"x" * 3000, b'"}')),
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 413


def test_admin_auth_and_ranked_search(client: TestClient) -> None:
    payload = {"question": _QUESTION}
    assert client.post("/search", json=payload).status_code == 403
    assert client.post(
        "/search", json=payload, headers={"X-Admin-Key": "wrong"},
    ).status_code == 403

    response = client.post("/search", json=payload, headers=_HEADERS)
    assert response.status_code == 200
    assert response.json() == [{
        "chunk_id": 7, "document_id": 5, "title": "Review", "url": _CHUNK.source_url,
        "score": 0.5, "ranks": {"dense": 1}, "snippet": _CHUNK.content[:300],
    }]


def test_documents_lists_active_records_for_admin(client: TestClient) -> None:
    with app.state.resources.session_factory.begin() as session:
        source = SourceRegistry(source="notion", external_id=str(uuid4()), source_type="page")
        session.add(source)
        session.flush()
        active, stale = [
            Document(
                approved_via_source_id=source.id, source="notion", external_id=str(uuid4()),
                title=f"Synthetic {status}", source_url=_CHUNK.source_url, content_hash="hash",
                status=status, document_kind="task", record_status="scheduled",
            )
            for status in ("active", "stale")
        ]
        session.add_all([active, stale])
        session.flush()
        active_id = active.id

    assert client.get("/documents").status_code == 403
    assert client.get("/documents", headers={"X-Admin-Key": "wrong"}).status_code == 403
    response = client.get("/documents", headers=_HEADERS)
    assert response.status_code == 200
    assert response.json() == [{
        "id": active_id, "title": "Synthetic active", "url": _CHUNK.source_url,
        "kind": "task", "record_status": "scheduled", "data_source_id": None,
        "last_modified": None,
    }]


def test_admin_routes_are_disabled_without_a_key(
    monkeypatch: pytest.MonkeyPatch, client: TestClient,
) -> None:
    monkeypatch.setattr(app.state.resources.settings, "admin_api_key", None)
    assert client.get("/documents", headers=_HEADERS).status_code == 403
    assert client.post("/search", headers=_HEADERS, json={"question": _QUESTION}).status_code == 403


@pytest.mark.parametrize(("error_type", "detail"), [
    (LLMError, "RAG model provider unavailable"),
    (RetrievalError, "RAG retrieval unavailable"),
])
def test_pipeline_failure_returns_a_sanitized_503(
    client: TestClient, caplog: pytest.LogCaptureFixture,
    error_type: type[Exception], detail: str,
) -> None:
    class FailingRetrieval(FakeRetrieval):
        async def retrieve(
            self, question: str, decision: RouteDecision, *, mode: str | None = None,
        ) -> list[RetrievedChunk]:
            raise error_type("Synthetic secret and document text")

    retrieval = FailingRetrieval([], RouteDecision(mode="lookup"))
    app.dependency_overrides[get_retrieval] = lambda: retrieval
    response = client.post("/ask", json={"question": _QUESTION})
    assert response.status_code == 503
    assert response.json() == {"detail": detail}
    assert caplog.messages == [error_type.__name__]


def test_startup_rejects_wrong_embedding_dimensions(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, EMBEDDING_DIMENSIONS=100)
    monkeypatch.setattr("app.main.get_settings", lambda: settings)
    with pytest.raises(RuntimeError, match="1536"), TestClient(app):
        pytest.fail("Expected lifespan startup to reject incompatible dimensions")
