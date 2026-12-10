"""Assemble the configured retrievers and route against the current project catalog."""

import asyncio

from app.config import Settings
from app.domain.evidence import RetrievedChunk
from app.generation.base import LLMProvider
from app.ingestion.embeddings import EmbeddingProvider
from app.retrieval.base import RetrievalFilters, RouteDecision
from app.retrieval.dense import DenseRetriever
from app.retrieval.hybrid import HybridRetriever, retrieve_for_question
from app.retrieval.keyword import KeywordRetriever
from app.retrieval.listing import ListingRetriever
from app.retrieval.router import ProjectCatalogEntry, QueryRouter, load_project_catalog
from app.retrieval.sql import SessionFactory


class RetrievalPipeline:
    def __init__(
        self, settings: Settings, *,
        session_factory: SessionFactory, embedder: EmbeddingProvider, llm: LLMProvider,
    ) -> None:
        self._settings = settings
        self._sessions = session_factory
        self._llm = llm
        self._dense = DenseRetriever(session_factory, embedder)
        self._hybrid = HybridRetriever(
            self._dense, KeywordRetriever(session_factory), rrf_k=settings.rrf_k,
            per_doc_cap=settings.max_chunks_per_document, top_k=settings.retrieval_top_k,
            candidates=settings.retrieval_candidates,
        )
        self._listing = ListingRetriever(session_factory, settings.listing_max_records)

    async def route(self, question: str) -> RouteDecision:
        catalog = await asyncio.to_thread(self._load_catalog)
        return await QueryRouter(self._llm, self._settings, catalog).route(question)

    def _load_catalog(self) -> list[ProjectCatalogEntry]:
        with self._sessions() as session:
            return load_project_catalog(session)

    async def retrieve(
        self, question: str, decision: RouteDecision, *, mode: str | None = None,
    ) -> list[RetrievedChunk]:
        settings = self._settings
        if mode is not None:
            if mode not in ("dense", "hybrid", "hybrid_listing"):
                raise ValueError("Invalid retrieval mode")
            settings = settings.model_copy(update={"retrieval_mode": mode})
        return await retrieve_for_question(
            question, decision, settings, dense=self._dense,
            hybrid=self._hybrid, listing=self._listing,
        )

    async def status_counts(self, filters: RetrievalFilters | None) -> dict[str, int]:
        return await self._listing.status_counts(filters)


def build_retrieval_pipeline(
    settings: Settings, *,
    session_factory: SessionFactory, embedder: EmbeddingProvider, llm: LLMProvider,
) -> RetrievalPipeline:
    return RetrievalPipeline(settings, session_factory=session_factory, embedder=embedder, llm=llm)
