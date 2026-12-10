"""Grounded answer and citation contracts.

Citation URLs always come from stored document rows resolved in server code,
never from model output.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AnswerMode = Literal["lookup", "listing", "draft"]


class Citation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    document_id: int
    chunk_id: int
    title: str
    source: Literal["notion", "box"]
    url: str | None
    heading_path: list[str] = Field(default_factory=list)


class AnswerResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: str
    has_answer: bool
    mode: AnswerMode
    citations: list[Citation] = Field(default_factory=list)
    # Notes from the model about what the evidence did not cover.
    unsupported_notes: str | None = None
    # Diagnostics for evaluation; never include restricted content here.
    retrieved_chunk_ids: list[int] = Field(default_factory=list)
    dropped_citation_labels: list[str] = Field(default_factory=list)
    latency_ms: int = 0
