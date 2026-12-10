"""Shared service dependencies, request bounds, and admin authorization."""

import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request, Response
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session, sessionmaker
from starlette.types import Message

from app.api.schemas import QuestionRequest
from app.config import Settings
from app.generation.base import LLMProvider
from app.ingestion.embeddings import EmbeddingProvider
from app.services.ask import Retrieval


@dataclass(frozen=True, slots=True)
class Resources:
    settings: Settings
    session_factory: sessionmaker[Session]
    embedder: EmbeddingProvider
    llm: LLMProvider


def get_resources(request: Request) -> Resources:
    return request.app.state.resources


ResourcesDep = Annotated[Resources, Depends(get_resources)]


def get_retrieval(request: Request) -> Retrieval:
    return request.app.state.retrieval


RetrievalDep = Annotated[Retrieval, Depends(get_retrieval)]


def require_admin(
    resources: ResourcesDep, key: Annotated[str | None, Header(alias="X-Admin-Key")] = None,
) -> None:
    configured = resources.settings.admin_api_key
    expected = configured.get_secret_value() if configured is not None else ""
    if not expected or not secrets.compare_digest((key or "").encode(), expected.encode()):
        raise HTTPException(status_code=403, detail="Forbidden")


def get_question(body: QuestionRequest, resources: ResourcesDep) -> str:
    if not body.question.strip() or len(body.question) > resources.settings.max_question_chars:
        raise HTTPException(status_code=422, detail="Invalid question length")
    try:
        body.question.encode("utf-8")
    except UnicodeEncodeError:
        raise HTTPException(status_code=422, detail="Invalid question encoding") from None
    return body.question


QuestionDep = Annotated[str, Depends(get_question)]


class BoundedQuestionRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handle = super().get_route_handler()

        async def bounded(request: Request) -> Response:
            # A supplementary-plane character can occupy 12 bytes as two JSON escapes.
            limit = request.app.state.body_limit
            received = 0

            async def receive() -> Message:
                nonlocal received
                message = await request.receive()
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail="Request body too large")
                return message

            return await handle(Request(request.scope, receive))

        return bounded
