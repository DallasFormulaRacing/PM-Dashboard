"""HTTP request and response schemas for the RAG service."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.answers import AnswerMode, Citation
from app.domain.evidence import RetrieverName


class QuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: str = Field(min_length=1)


class AskResponse(BaseModel):
    answer: str
    has_answer: bool
    mode: AnswerMode
    citations: list[Citation]
    latency_ms: int


class SearchChunk(BaseModel):
    chunk_id: int
    document_id: int
    title: str
    url: str | None
    ranks: dict[RetrieverName, int]
    score: float
    snippet: str


class ActiveDocument(BaseModel):
    id: int
    title: str
    url: str | None
    kind: str | None
    record_status: str | None
    data_source_id: str | None
    last_modified: datetime | None


class HealthResponse(BaseModel):
    status: Literal["ok", "unavailable"]
    database: Literal["ok", "unavailable"]
    pgvector: str | None
