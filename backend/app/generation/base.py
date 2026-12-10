"""Language model provider interfaces.

Implementations: ``GeminiLLMProvider`` (live, with fallback models on 429/503)
and ``FakeLLMProvider`` (scripted, offline tests).
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


class LLMError(RuntimeError):
    """Generation failed or returned invalid JSON. Never contains secrets or prompt text."""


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
