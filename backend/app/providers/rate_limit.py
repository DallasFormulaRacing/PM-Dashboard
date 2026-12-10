"""Request pacing and bounded retries shared by the Gemini providers."""

from __future__ import annotations

import asyncio
import math
import random
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import quote

import httpx

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]
_MAX_ATTEMPTS = 5
_MAX_RETRY_DELAY = 30.0
MODEL_FALLBACK_STATUSES = {429, 503}
_RETRYABLE_STATUSES = {429, 500, 502, 503, 504}
_GOOGLE_ERROR_STATUSES = {
    "CANCELLED", "UNKNOWN", "INVALID_ARGUMENT", "DEADLINE_EXCEEDED", "NOT_FOUND",
    "ALREADY_EXISTS", "PERMISSION_DENIED", "RESOURCE_EXHAUSTED", "FAILED_PRECONDITION",
    "ABORTED", "OUT_OF_RANGE", "UNIMPLEMENTED", "INTERNAL", "UNAVAILABLE", "DATA_LOSS",
    "UNAUTHENTICATED",
}


class RateLimiter:
    """Space requests evenly across concurrent calls on one provider instance."""

    def __init__(
        self, rpm: int, *, sleep: Sleep = asyncio.sleep, clock: Clock = time.monotonic,
    ) -> None:
        if rpm <= 0:
            raise ValueError("Requests per minute must be positive")
        self._interval = 60 / rpm
        self._sleep = sleep
        self._clock = clock
        self._lock = asyncio.Lock()
        self._next_request = -math.inf

    async def acquire(self) -> None:
        async with self._lock:
            delay = self._next_request - self._clock()
            if delay > 0:
                await self._sleep(delay)
            self._next_request = max(self._clock(), self._next_request) + self._interval


class GeminiRequestError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def response_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except (ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            deadline = parsedate_to_datetime(value)
        except (ValueError, OverflowError):
            return None
        if deadline.tzinfo is None:
            deadline = deadline.replace(tzinfo=UTC)
        return max(0.0, (deadline - datetime.now(UTC)).total_seconds())
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _backoff(attempt: int) -> float:
    base = 2**attempt
    return min(_MAX_RETRY_DELAY, base + random.uniform(0.0, base))


class GeminiRequester:
    def __init__(
        self, api_key: str, base_url: str, rpm: int, timeout: float,
        client: httpx.AsyncClient | None, *, sleep: Sleep, clock: Clock,
    ) -> None:
        self._headers = {"x-goog-api-key": api_key}
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._client = client
        self._sleep = sleep
        self._limiter = RateLimiter(rpm, sleep=sleep, clock=clock)

    async def post(
        self, model: str, method: str, body: dict[str, Any], *,
        overload_attempts: int | None = None,
    ) -> dict[str, Any]:
        model_path = quote(model.removeprefix("models/"), safe="")
        url = f"{self._base_url}/models/{model_path}:{method}"
        if self._client is not None:
            return await self._post(self._client, url, body, overload_attempts)
        async with httpx.AsyncClient() as client:
            return await self._post(client, url, body, overload_attempts)

    async def _post(
        self, client: httpx.AsyncClient, url: str, body: dict[str, Any],
        overload_attempts: int | None,
    ) -> dict[str, Any]:
        for attempt in range(_MAX_ATTEMPTS):
            await self._limiter.acquire()
            last_attempt = attempt == _MAX_ATTEMPTS - 1
            try:
                response = await client.post(
                    url, headers=self._headers, json=body, timeout=self._timeout,
                    follow_redirects=False,
                )
            except httpx.TransportError:
                if last_attempt:
                    raise GeminiRequestError("Gemini transport failed after retries") from None
                await self._sleep(_backoff(attempt))
                continue
            except (httpx.RequestError, httpx.InvalidURL, TypeError, ValueError, RecursionError):
                raise GeminiRequestError("Gemini request failed") from None

            if response.is_success:
                return response_object(response)
            if overload_attempts is not None and response.status_code in MODEL_FALLBACK_STATUSES:
                last_attempt = last_attempt or attempt + 1 >= overload_attempts
            if response.status_code in _RETRYABLE_STATUSES and not last_attempt:
                delay = _retry_after(response)
                if delay is None or delay <= _MAX_RETRY_DELAY:
                    await self._sleep(_backoff(attempt) if delay is None else delay)
                    continue

            error = response_object(response).get("error")
            status = error.get("status") if isinstance(error, dict) else None
            message = f"Gemini HTTP {response.status_code}"
            if isinstance(status, str) and status in _GOOGLE_ERROR_STATUSES:
                message += f" ({status})"
            raise GeminiRequestError(message, response.status_code)

        raise AssertionError("Gemini retry loop exited unexpectedly")
