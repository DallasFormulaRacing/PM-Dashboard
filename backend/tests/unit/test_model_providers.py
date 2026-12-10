"""Offline contract tests for Gemini and the scripted providers."""

import asyncio
import json
import math
import traceback
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest

from app.config import Settings
from app.generation.base import (
    FakeLLMProvider,
    GeminiLLMProvider,
    LLMError,
    build_llm_provider,
)
from app.ingestion.embeddings import (
    EmbeddingError,
    FakeEmbeddingProvider,
    GeminiEmbeddingProvider,
    build_embedding_provider,
)

KEY = "synthetic-gemini-key"
BASE_URL = "https://example.test/v1beta/"
SYSTEM = "Private synthetic system instructions"
USER = "Private synthetic user prompt"
SCHEMA = {"type": "object", "properties": {"ok": {"type": "boolean"}}}


@dataclass
class FakeClock:
    now: float = 0.0
    delays: list[float] = field(default_factory=list)

    def read(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.delays.append(seconds)
        await asyncio.sleep(0)
        self.now += seconds


def _embed_provider(client: httpx.AsyncClient, clock: FakeClock) -> GeminiEmbeddingProvider:
    return GeminiEmbeddingProvider(
        KEY, "gemini-embedding-001", 2, BASE_URL, 120, 5, client,
        sleep=clock.sleep, clock=clock.read,
    )


def _llm_provider(client: httpx.AsyncClient, clock: FakeClock) -> GeminiLLMProvider:
    return GeminiLLMProvider(
        KEY, "flash", ["flash-lite"], BASE_URL, 120, 5, client,
        sleep=clock.sleep, clock=clock.read,
    )


def _assert_auth(request: httpx.Request) -> None:
    assert request.method == "POST"
    assert request.headers["x-goog-api-key"] == KEY
    assert KEY not in str(request.url)
    assert not request.url.query


def _candidate(text: str) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def test_gemini_embeddings_batch_in_order_and_use_query_task() -> None:
    batches: list[list[dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _assert_auth(request)
        assert request.url.path == "/v1beta/models/gemini-embedding-001:batchEmbedContents"
        batch = json.loads(request.content)["requests"]
        batches.append(batch)
        return httpx.Response(200, json={"embeddings": [
            {"values": [int(item["content"]["parts"][0]["text"]), 1]} for item in batch
        ]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = _embed_provider(client, FakeClock())
            assert await provider.embed_documents([]) == []
            with pytest.raises(EmbeddingError, match="titles"):
                await provider.embed_documents(["1"], [])
            texts = [str(i) for i in range(1, 206)]
            vectors = await provider.embed_documents(texts, ["First title", *([None] * 204)])
            for i, vector in enumerate(vectors, 1):
                assert vector == pytest.approx([i / math.hypot(i, 1), 1 / math.hypot(i, 1)])
            assert await provider.embed_query("0") == [0.0, 1.0]

    asyncio.run(scenario())
    assert [len(batch) for batch in batches] == [100, 100, 5, 1]
    first, *rest = [item for batch in batches[:3] for item in batch]
    assert first == {
        "model": "models/gemini-embedding-001", "taskType": "RETRIEVAL_DOCUMENT",
        "content": {"parts": [{"text": "1"}]}, "title": "First title", "outputDimensionality": 2,
    }
    assert all(item["taskType"] == "RETRIEVAL_DOCUMENT" and "title" not in item for item in rest)
    assert batches[3] == [{
        "model": "models/gemini-embedding-001", "taskType": "RETRIEVAL_QUERY",
        "content": {"parts": [{"text": "0"}]}, "outputDimensionality": 2,
    }]


@pytest.mark.parametrize("values", [[1], [0, 0], [float("nan"), 1], [True, 1], ["1", 1]])
def test_gemini_rejects_invalid_embedding_vectors(values: list[Any]) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json.dumps({"embeddings": [{"values": values}]}))

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(EmbeddingError):
                await _embed_provider(client, FakeClock()).embed_query(USER)

    asyncio.run(scenario())


def test_embedding_retries_429_and_spaces_concurrent_requests() -> None:
    clock = FakeClock()
    starts: list[float] = []

    def handler(_: httpx.Request) -> httpx.Response:
        starts.append(clock.now)
        if len(starts) == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        return httpx.Response(200, json={"embeddings": [{"values": [3, 4]}]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = _embed_provider(client, clock)
            assert await provider.embed_query("retry") == pytest.approx([0.6, 0.8])
            await asyncio.gather(*(provider.embed_query(str(i)) for i in range(3)))

    asyncio.run(scenario())
    assert starts == [0.0, 3.0, 3.5, 4.0, 4.5]
    assert clock.delays == [3.0, 0.5, 0.5, 0.5]


@pytest.mark.parametrize("status, code", [(400, "INVALID_ARGUMENT"), (401, "UNAUTHENTICATED"),
                                          (403, "PERMISSION_DENIED"), (403, USER)])
def test_http_errors_only_include_sanitized_status(status: int, code: str) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(status, json={"error": {"status": code, "message": f"{KEY} {USER}"}})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            clock = FakeClock()
            with pytest.raises(EmbeddingError) as embedding:
                await _embed_provider(client, clock).embed_query(USER)
            with pytest.raises(LLMError) as llm:
                await _llm_provider(client, clock).generate_json(SYSTEM, USER, SCHEMA)
        expected = f"Gemini HTTP {status}" + (f" ({code})" if code != USER else "")
        assert str(embedding.value) == str(llm.value) == expected

    asyncio.run(scenario())
    assert calls == 2


def test_transport_errors_retry_and_do_not_expose_underlying_exception() -> None:
    clock = FakeClock()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout(f"{KEY} {SYSTEM} {USER}", request=request)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(LLMError, match="transport failed after retries") as error:
                await _llm_provider(client, clock).generate_json(SYSTEM, USER, SCHEMA)
        formatted = "".join(traceback.format_exception(error.value))
        assert all(private not in formatted for private in (KEY, SYSTEM, USER))

    asyncio.run(scenario())
    assert calls == 5
    assert len(clock.delays) == 4
    assert all(2**i <= delay <= min(30, 2**(i + 1)) for i, delay in enumerate(clock.delays))


@pytest.mark.parametrize("status", [429, 503])
def test_llm_uses_model_override_then_fallback_for_persistent_overload(status: int) -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        _assert_auth(request)
        paths.append(request.url.path)
        assert json.loads(request.content) == {
            "systemInstruction": {"parts": [{"text": SYSTEM}]},
            "contents": [{"role": "user", "parts": [{"text": USER}]}],
            "generationConfig": {
                "temperature": 0.25,
                "responseMimeType": "application/json",
                "responseSchema": SCHEMA,
            },
        }
        if "judge" in request.url.path:
            return httpx.Response(status, headers={"Retry-After": "1"})
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [
            {"thought": True, "text": "discard this"}, {"text": '{"ok"'}, {"text": ":true}"},
        ]}}]})

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = _llm_provider(client, FakeClock())
            assert provider.last_model_used is None
            assert await provider.generate_json(
                SYSTEM, USER, SCHEMA, temperature=0.25, model="judge",
            ) == {"ok": True}
            assert provider.last_model_used == "flash-lite"

    asyncio.run(scenario())
    assert paths == ["/v1beta/models/judge:generateContent"] * 2 + [
        "/v1beta/models/flash-lite:generateContent",
    ]


@pytest.mark.parametrize("repaired", [True, False])
def test_llm_repairs_invalid_json_once_with_same_request(repaired: bool) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return _candidate(f"invalid JSON containing {USER}")
        return _candidate('{"ok": true}' if repaired else "[]")

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = _llm_provider(client, FakeClock())
            if repaired:
                assert await provider.generate_json(SYSTEM, USER, SCHEMA) == {"ok": True}
                assert provider.last_model_used == "flash"
            else:
                with pytest.raises(LLMError, match="invalid JSON") as error:
                    await provider.generate_json(SYSTEM, USER, SCHEMA)
                assert USER not in str(error.value)
                assert provider.last_model_used is None

    asyncio.run(scenario())
    assert len(requests) == 2
    assert requests[0].url == requests[1].url
    assert requests[0].content == requests[1].content


@pytest.mark.parametrize(("payload", "category"), [
    ({"promptFeedback": {"blockReason": USER}}, "blocked the prompt"),
    ({"candidates": []}, "no candidate"),
    *[({"candidates": [{"finishReason": reason}]}, reason)
      for reason in ("SAFETY", "RECITATION", "MAX_TOKENS")],
])
def test_llm_reports_terminal_response_categories(payload: dict[str, Any], category: str) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=payload)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(LLMError, match=category) as error:
                await _llm_provider(client, FakeClock()).generate_json(SYSTEM, USER, SCHEMA)
            assert USER not in str(error.value)

    asyncio.run(scenario())
    assert calls == 1


def test_fake_embeddings_are_deterministic_and_rank_shared_tokens_higher() -> None:
    async def scenario() -> None:
        provider = FakeEmbeddingProvider()
        query = await provider.embed_query("BATTERY voltage!")
        identical, related, unrelated, blank = await provider.embed_documents(
            [" voltage battery ", "battery voltage sensor", "office parking", ""],
        )
        assert query == identical == await FakeEmbeddingProvider().embed_query("battery voltage")
        assert math.dist(query, related) < math.dist(query, unrelated)
        assert all(len(vector) == 1536 and math.hypot(*vector) == pytest.approx(1) for vector in (
            query, related, unrelated, blank,
        ))
        assert provider.calls == 2
        assert provider.texts_embedded == 5

    asyncio.run(scenario())


def test_fake_llm_scripts_responses_and_records_calls() -> None:
    async def scenario() -> None:
        provider = FakeLLMProvider([{"ok": False}, {"ok": True}])
        assert await provider.generate_json(SYSTEM, USER, SCHEMA) == {"ok": False}
        assert await provider.generate_json(SYSTEM, USER, SCHEMA, model="judge") == {"ok": True}
        with pytest.raises(LLMError, match="queue is empty"):
            await provider.generate_json(SYSTEM, USER, SCHEMA)
        assert provider.calls == [(SYSTEM, USER, SCHEMA)] * 3

        callback = FakeLLMProvider(
            lambda system, user, schema: {"ok": system != user and bool(schema)},
        )
        assert await callback.generate_json(SYSTEM, USER, SCHEMA) == {"ok": True}
        assert callback.calls == [(SYSTEM, USER, SCHEMA)]

    asyncio.run(scenario())


def test_provider_builders_use_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    settings = Settings(_env_file=None, EMBEDDING_PROVIDER="gemini", LLM_PROVIDER="gemini")
    with pytest.raises(EmbeddingError, match="GEMINI_API_KEY"):
        build_embedding_provider(settings)
    with pytest.raises(LLMError, match="GEMINI_API_KEY"):
        build_llm_provider(settings)

    fake = Settings(
        _env_file=None, EMBEDDING_PROVIDER="fake", LLM_PROVIDER="fake", EMBEDDING_DIMENSIONS=42,
    )
    assert isinstance(embedding := build_embedding_provider(fake), FakeEmbeddingProvider)
    assert embedding.dimensions == 42
    assert isinstance(build_llm_provider(fake), FakeLLMProvider)

    gemini = Settings(
        _env_file=None, EMBEDDING_PROVIDER="gemini", LLM_PROVIDER="gemini", GEMINI_API_KEY=KEY,
        EMBEDDING_MODEL="custom-embed", EMBEDDING_DIMENSIONS=7, LLM_MODEL="custom-llm",
    )
    assert isinstance(embedding := build_embedding_provider(gemini), GeminiEmbeddingProvider)
    assert (embedding.model, embedding.dimensions) == ("custom-embed", 7)
    assert isinstance(llm := build_llm_provider(gemini), GeminiLLMProvider)
    assert llm.model == "custom-llm"
