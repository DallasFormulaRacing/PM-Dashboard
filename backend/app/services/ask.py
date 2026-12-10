"""Route questions, generate grounded answers, and persist text-free diagnostics."""

import asyncio
import hashlib
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.db.models import AnswerLog
from app.domain.answers import AnswerResult
from app.domain.evidence import RetrievedChunk
from app.generation.answer import ABSTENTION, generate_answer
from app.generation.base import LLMError, LLMProvider
from app.generation.prompts import pack_evidence
from app.ingestion.embeddings import EmbeddingError, EmbeddingProvider
from app.retrieval.base import RetrievalFilters, RouteDecision

try:
    from app.retrieval.sql import RetrievalError
except ModuleNotFoundError as error:
    if error.name != "app.retrieval.sql":
        raise

    class RetrievalError(RuntimeError):
        """Retrieval failure type for use before the retrieval workstream is available."""


logger = logging.getLogger(__name__)


class AskUnavailableError(RuntimeError):
    """A sanitized provider, timeout, or database failure."""


class Retrieval(Protocol):
    async def route(self, question: str) -> RouteDecision: ...

    async def retrieve(
        self, question: str, decision: RouteDecision, *, mode: str | None = None,
    ) -> list[RetrievedChunk]: ...

    async def status_counts(self, filters: RetrievalFilters) -> dict[str, int]: ...


def build_retrieval(
    settings: Settings,
    *,
    session_factory: sessionmaker[Session],
    embedder: EmbeddingProvider,
    llm: LLMProvider,
) -> Retrieval:
    from app.retrieval.pipeline import build_retrieval_pipeline

    return build_retrieval_pipeline(
        settings, session_factory=session_factory, embedder=embedder, llm=llm,
    )


def _unavailable(error: Exception, message: str) -> AskUnavailableError:
    logger.warning("%s", type(error).__name__)
    return AskUnavailableError(message)


@asynccontextmanager
async def service_deadline(settings: Settings) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout(settings.ask_timeout_seconds):
            yield
    except TimeoutError as error:
        raise _unavailable(error, "RAG operation timed out") from None
    except (EmbeddingError, LLMError) as error:
        raise _unavailable(error, "RAG model provider unavailable") from None
    except SQLAlchemyError as error:
        raise _unavailable(error, "RAG database unavailable") from None
    except RetrievalError as error:
        raise _unavailable(error, "RAG retrieval unavailable") from None


def _log_answer(
    session_factory: sessionmaker[Session],
    question: str,
    result: AnswerResult,
    model: str,
) -> None:
    with session_factory.begin() as session:
        session.add(AnswerLog(
            question_sha256=hashlib.sha256(question.encode()).hexdigest(),
            mode=result.mode,
            retrieved_chunk_ids=result.retrieved_chunk_ids,
            cited_chunk_ids=[citation.chunk_id for citation in result.citations],
            has_answer=result.has_answer,
            latency_ms=result.latency_ms,
            model=model,
        ))


async def answer_question(
    question: str,
    *,
    settings: Settings,
    session_factory: sessionmaker[Session],
    embedder: EmbeddingProvider,
    llm: LLMProvider,
    retrieval: Retrieval | None = None,
) -> AnswerResult:
    started = time.monotonic()
    async with service_deadline(settings):
        if retrieval is None:
            retrieval = build_retrieval(
                settings, session_factory=session_factory, embedder=embedder, llm=llm,
            )
        decision = await retrieval.route(question)
        chunks = await retrieval.retrieve(question, decision)
        result = AnswerResult(answer=ABSTENTION, has_answer=False, mode=decision.mode)
        model = llm.model
        if chunks:
            counts = (
                await retrieval.status_counts(decision.filters)
                if decision.mode == "listing" else None
            )
            packed = pack_evidence(
                chunks,
                evidence_token_budget=settings.evidence_token_budget,
                stale_after_days=settings.stale_after_days,
                mode=decision.mode,
                status_counts=counts,
            )
            if packed.evidence:
                result = await generate_answer(
                    question, decision.mode, packed, llm,
                    stale_after_days=settings.stale_after_days,
                )
                model = getattr(llm, "last_model_used", None) or model

        result.retrieved_chunk_ids = [chunk.chunk_id for chunk in chunks]
        result.latency_ms = int((time.monotonic() - started) * 1000)
    try:
        await asyncio.to_thread(_log_answer, session_factory, question, result, model)
    except Exception as error:  # noqa: BLE001 - log persistence is best effort.
        logger.warning("%s", type(error).__name__)

    return result
