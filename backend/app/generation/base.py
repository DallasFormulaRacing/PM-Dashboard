"""Language model provider interfaces.

Implementations: ``GeminiLLMProvider`` (live, with fallback models on 429/503)
and ``FakeLLMProvider`` (scripted, offline tests).
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, runtime_checkable

import httpx

from app.providers.rate_limit import (
    MODEL_FALLBACK_STATUSES,
    Clock,
    GeminiRequester,
    GeminiRequestError,
    Sleep,
)

if TYPE_CHECKING:
    from app.config import Settings


class LLMError(RuntimeError):
    """Generation failed or returned invalid JSON. Never contains secrets or prompt text."""

    def __init__(self, message: str, *, category: str | None = None) -> None:
        super().__init__(message)
        self.category = category


@runtime_checkable
class LLMProvider(Protocol):
    model: str

    async def generate_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        temperature: float = 0.0,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Return a JSON object conforming to ``schema`` (OpenAPI-subset JSON schema)."""
        ...


def _reject_json_constant(_value: str) -> NoReturn:
    raise ValueError("Non-JSON numeric constant")


def _candidate_json(payload: dict[str, Any]) -> dict[str, Any] | None:
    feedback = payload.get("promptFeedback")
    if isinstance(feedback, dict) and feedback.get("blockReason"):
        raise LLMError("Gemini blocked the prompt")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise LLMError("Gemini returned no candidate")

    candidate = candidates[0]
    finish_reason = candidate.get("finishReason")
    if finish_reason in ("SAFETY", "RECITATION", "MAX_TOKENS"):
        raise LLMError(f"Gemini generation stopped ({finish_reason})")
    content = candidate.get("content")
    parts = content.get("parts") if isinstance(content, dict) else None
    text = "".join(
        part["text"] for part in (parts if isinstance(parts, list) else [])
        if isinstance(part, dict) and part.get("thought") is not True
        and isinstance(part.get("text"), str)
    )
    try:
        result = json.loads(text, parse_constant=_reject_json_constant)
    except (ValueError, RecursionError):
        result = None
    if isinstance(result, dict):
        return result
    if finish_reason not in (None, "STOP", "FINISH_REASON_UNSPECIFIED"):
        message = "Gemini generation stopped"
        if isinstance(finish_reason, str) and re.fullmatch(r"[A-Z_]+", finish_reason):
            message += f" ({finish_reason})"
        raise LLMError(message)
    return None


class GeminiLLMProvider:
    """Generate JSON and track the model that produced the last successful result."""

    def __init__(
        self, api_key: str, model: str, fallback_models: Sequence[str], base_url: str,
        rpm: int, timeout: float, client: httpx.AsyncClient | None = None, *,
        sleep: Sleep = asyncio.sleep, clock: Clock = time.monotonic,
    ) -> None:
        self.model = model
        self.last_model_used: str | None = None
        self._fallback_models = tuple(fallback_models)
        self._requester = GeminiRequester(
            api_key, base_url, rpm, timeout, client, sleep=sleep, clock=clock,
        )

    async def generate_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        temperature: float = 0.0,
        model: str | None = None,
    ) -> dict[str, Any]:
        self.last_model_used = None
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {
                "temperature": temperature,
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        models = tuple(dict.fromkeys((model or self.model, *self._fallback_models)))
        repair_available = True
        for index, candidate_model in enumerate(models):
            has_fallback = index + 1 < len(models)
            overload_attempts = 2 if has_fallback else None
            try:
                payload = await self._requester.post(
                    candidate_model, "generateContent", body, overload_attempts=overload_attempts,
                )
                result = _candidate_json(payload)
                if result is None and repair_available:
                    repair_available = False
                    payload = await self._requester.post(
                        candidate_model, "generateContent", body,
                        overload_attempts=overload_attempts,
                    )
                    result = _candidate_json(payload)
            except GeminiRequestError as error:
                if error.status_code in MODEL_FALLBACK_STATUSES and has_fallback:
                    continue
                raise LLMError(str(error)) from None
            if result is None:
                raise LLMError(
                    "Gemini returned invalid JSON or a non-object response", category="invalid_json",
                )
            self.last_model_used = candidate_model
            return result
        raise AssertionError("Gemini model selection exited unexpectedly")


class FakeLLMProvider:
    model = "fake-llm"

    def __init__(
        self,
        responses: list[dict[str, Any]] | Callable[[str, str, dict[str, Any]], dict[str, Any]],
    ) -> None:
        self._respond = responses if callable(responses) else None
        self._responses = deque() if callable(responses) else deque(responses)
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def generate_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        temperature: float = 0.0,
        model: str | None = None,
    ) -> dict[str, Any]:
        self.calls.append((system, user, schema))
        if self._respond is not None:
            return self._respond(system, user, schema)
        if not self._responses:
            raise LLMError("Fake LLM response queue is empty")
        return self._responses.popleft()


def _minimal_object(schema: dict[str, Any]) -> dict[str, Any]:
    properties = schema.get("properties", {})
    return {name: _minimal_value(properties.get(name, {})) for name in schema.get("required", [])}


def _minimal_value(schema: dict[str, Any]) -> Any:
    if enum := schema.get("enum"):
        return enum[0]
    value_type = schema.get("type")
    if schema.get("nullable") or (isinstance(value_type, list) and "null" in value_type):
        return None
    value_type = value_type.lower() if isinstance(value_type, str) else None
    if value_type == "object" or "properties" in schema:
        return _minimal_object(schema)
    if value_type == "array":
        return []
    return {"string": "", "boolean": False, "integer": 0, "number": 0}.get(value_type)


def _fake_response(_system: str, _user: str, schema: dict[str, Any]) -> dict[str, Any]:
    if "has_answer" in schema.get("properties", {}):
        return {
            "answer": "Offline fake provider: no answer.",
            "has_answer": False,
            "citations": [],
            "unsupported_notes": "fake provider",
        }
    return _minimal_object(schema)


def build_llm_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "fake":
        return FakeLLMProvider(_fake_response)
    api_key = settings.gemini_api_key.get_secret_value().strip() if settings.gemini_api_key else ""
    if not api_key:
        raise LLMError("GEMINI_API_KEY is required for Gemini generation")
    return GeminiLLMProvider(
        api_key=api_key,
        model=settings.llm_model,
        fallback_models=settings.llm_fallback_models,
        base_url=settings.gemini_api_base_url,
        rpm=settings.gemini_requests_per_minute,
        timeout=settings.model_request_timeout_seconds,
    )
