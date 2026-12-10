"""Regression tests for Gemini retry bounds and offline provider defaults."""

import asyncio
from datetime import UTC, datetime, timedelta, tzinfo
from email.utils import format_datetime

import httpx
import pytest

from app.config import Settings
from app.generation.base import FakeLLMProvider, GeminiLLMProvider, LLMError, build_llm_provider
from app.ingestion.embeddings import build_embedding_provider
from app.providers import rate_limit
from app.providers.rate_limit import GeminiRequester, GeminiRequestError

KEY = "synthetic-key"
BASE_URL = "https://gemini.example.test"


@pytest.mark.parametrize(
    "retry_after", ["30", "86400", "1e9", "date:30", "date:86400", "date:1e9"],
)
def test_retry_after_cap(retry_after: str, monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 10, tzinfo=UTC)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            return now

    monkeypatch.setattr(rate_limit, "datetime", FixedDatetime)
    delays: list[float] = []
    calls = 0
    delay = float(retry_after.removeprefix("date:"))
    header = (
        format_datetime(now + timedelta(seconds=delay), usegmt=True)
        if retry_after.startswith("date:")
        else retry_after
    )

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": header})
        return httpx.Response(200, json={"ok": True})

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            requester = GeminiRequester(
                KEY, BASE_URL, 60, 5, client, sleep=sleep, clock=lambda: sum(delays),
            )
            if delay > 30:
                with pytest.raises(GeminiRequestError, match="^Gemini HTTP 429$") as error:
                    await requester.post("flash", "generateContent", {})
                assert error.value.status_code == 429
            else:
                assert await requester.post("flash", "generateContent", {}) == {"ok": True}

    asyncio.run(scenario())
    expected_delays = [30.0] if delay == 30 else []
    assert delays == expected_delays
    assert calls == 1 + len(expected_delays)


@pytest.mark.parametrize(
    ("reason", "message"),
    [
        ("PROHIBITED_CONTENT", "Gemini generation stopped (PROHIBITED_CONTENT)"),
        ("OTHER", "Gemini generation stopped (OTHER)"),
        ("untrusted finish detail", "Gemini generation stopped"),
        ("STOP", None),
        ("FINISH_REASON_UNSPECIFIED", None),
    ],
)
def test_finish_reason_controls_repair(reason: str, message: str | None) -> None:
    calls = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        candidate = (
            {"finishReason": reason}
            if calls == 1
            else {"content": {"parts": [{"text": '{"ok": true}'}]}}
        )
        return httpx.Response(200, json={"candidates": [candidate]})

    async def sleep(_: float) -> None:
        pass

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GeminiLLMProvider(KEY, "flash", [], BASE_URL, 60, 5, client, sleep=sleep)
            if message is None:
                assert await provider.generate_json("system", "user", {}) == {"ok": True}
            else:
                with pytest.raises(LLMError) as error:
                    await provider.generate_json("system", "user", {})
                assert str(error.value) == message

    asyncio.run(scenario())
    assert calls == (2 if message is None else 1)


@pytest.mark.parametrize("status", [429, 503])
def test_fallback_attempt_budgets_and_model_tracking(status: int) -> None:
    models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        models.append(request.url.path.rsplit("/", 1)[-1].split(":", 1)[0])
        if len(models) == 1:
            candidate = {"content": {"parts": [{"text": "{}"}]}}
            return httpx.Response(200, json={"candidates": [candidate]})
        return httpx.Response(status, headers={"Retry-After": "1"})

    async def sleep(_: float) -> None:
        pass

    async def scenario() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            provider = GeminiLLMProvider(
                KEY, "primary", ["secondary", "last"], BASE_URL, 60, 5, client, sleep=sleep,
            )
            assert await provider.generate_json("system", "user", {}) == {}
            assert provider.last_model_used == "primary"
            with pytest.raises(LLMError, match=f"^Gemini HTTP {status}$"):
                await provider.generate_json("system", "user", {})
            assert provider.last_model_used is None

    asyncio.run(scenario())
    assert models == ["primary"] * 3 + ["secondary"] * 2 + ["last"] * 5


def test_fake_factory_generates_abstention_and_minimal_required_object() -> None:
    provider = build_llm_provider(Settings(_env_file=None, LLM_PROVIDER="fake"))
    assert isinstance(provider, FakeLLMProvider)
    properties = {
        "label": {"type": "STRING"},
        "enabled": {"type": "boolean"},
        "items": {"type": "array"},
        "notes": {"type": "string", "nullable": True},
        "choice": {"type": "string", "enum": ["first", "second"]},
        "nested": {
            "type": "object",
            "properties": {"optional": {"type": "string"}, "count": {"type": "integer"}},
            "required": ["count"],
        },
        "optional": {"type": "string"},
    }

    async def scenario() -> None:
        assert await provider.generate_json(
            "system", "user", {"properties": {"has_answer": {"type": "boolean"}}},
        ) == {
            "answer": "Offline fake provider: no answer.",
            "has_answer": False,
            "citations": [],
            "unsupported_notes": "fake provider",
        }
        assert await provider.generate_json(
            "system", "user",
            {
                "properties": properties,
                "required": ["label", "enabled", "items", "notes", "choice", "nested"],
            },
        ) == {
            "label": "", "enabled": False, "items": [], "notes": None, "choice": "first",
            "nested": {"count": 0},
        }

    asyncio.run(scenario())


def test_gemini_factories_send_trimmed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(
        _env_file=None, GEMINI_API_KEY=f"  {KEY}\t", GEMINI_API_BASE_URL=BASE_URL,
        EMBEDDING_PROVIDER="gemini", LLM_PROVIDER="gemini", EMBEDDING_DIMENSIONS=2,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == KEY
        if request.url.path.endswith(":batchEmbedContents"):
            return httpx.Response(200, json={"embeddings": [{"values": [1, 0]}]})
        candidate = {"content": {"parts": [{"text": "{}"}]}}
        return httpx.Response(200, json={"candidates": [candidate]})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda: client_class(transport=httpx.MockTransport(handler)),
    )

    async def scenario() -> None:
        assert await build_embedding_provider(settings).embed_query("user") == [1.0, 0.0]
        assert await build_llm_provider(settings).generate_json("system", "user", {}) == {}

    asyncio.run(scenario())
