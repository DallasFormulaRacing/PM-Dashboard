"""Retriever interfaces and query-routing contracts.

Every retriever must restrict results in SQL to ``documents.status = 'active'``,
``documents.visibility = 'shared'`` and an enabled ``source_registry`` row
*before* ranking, so unauthorized chunks can never reach the LLM.
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from app.domain.answers import AnswerMode
from app.domain.evidence import RecordState, RetrievedChunk


class RetrievalFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    data_source_ids: list[str] = Field(default_factory=list)
    # Matches any element of the document's ancestor_path / data source name, case-insensitive.
    project_terms: list[str] = Field(default_factory=list)
    record_states: list[RecordState] = Field(default_factory=list)
    document_kinds: list[str] = Field(default_factory=list)
    assignee: str | None = None
    due_after: date | None = None
    due_before: date | None = None


class RouteDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: AnswerMode
    filters: RetrievalFilters = Field(default_factory=RetrievalFilters)
    origin: Literal["llm", "fallback"] = "fallback"


class Retriever(Protocol):
    async def retrieve(
        self, question: str, *, filters: RetrievalFilters | None = None, limit: int = 8,
    ) -> list[RetrievedChunk]:
        ...
