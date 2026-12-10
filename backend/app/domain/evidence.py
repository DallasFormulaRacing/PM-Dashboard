"""Retrieved evidence contracts shared by retrieval, generation, citations, and evaluation.

Only rows from active, shared documents of enabled sources may become a
``RetrievedChunk``; retrievers enforce that in SQL before ranking.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

RecordState = Literal["open", "completed"]
RetrieverName = Literal["dense", "keyword", "listing"]


class RetrievedChunk(BaseModel):
    """One stored chunk plus the document metadata needed to cite it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    chunk_id: int
    document_id: int
    external_id: str
    title: str
    source: Literal["notion", "box"]
    source_url: str | None
    content: str
    heading_path: list[str] = Field(default_factory=list)
    page_number: int | None = None
    section_reference: str | None = None
    document_kind: str | None = None
    record_status: str | None = None
    record_state: RecordState | None = None
    last_modified: datetime | None = None
    data_source_id: str | None = None
    # Fused score (higher is better) and the 1-based rank from each retriever that found it.
    score: float = 0.0
    ranks: dict[RetrieverName, int] = Field(default_factory=dict)


class Evidence(BaseModel):
    """A labelled chunk shown to the LLM. Labels are E1..En, assigned in packing order."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(pattern=r"^E[1-9][0-9]*$")
    chunk: RetrievedChunk
