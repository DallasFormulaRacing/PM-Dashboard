"""Validated YAML contracts for golden evaluation sets."""

from enum import StrEnum
from pathlib import Path
from re import fullmatch
from typing import Annotated, Self
from uuid import UUID

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)

from app.domain.answers import AnswerMode

NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
MatchGroup = Annotated[list[NonBlank], Field(min_length=1)]


def document_key(external_id: str) -> str:
    try:
        return _document_id(external_id)
    except ValueError:
        return external_id


def _document_id(value: str) -> str:
    if fullmatch(r"[0-9]+", value):
        return value
    try:
        return str(UUID(value))
    except ValueError:
        raise ValueError("Expected a Notion UUID or Box numeric string") from None


DocumentId = Annotated[str, Field(strict=True), AfterValidator(_document_id)]


class Category(StrEnum):
    DIRECT_FACT = "direct_fact"
    PARAPHRASE = "paraphrase"
    EXACT_IDENTIFIER = "exact_identifier"
    PROJECT_PROGRESS = "project_progress"
    TASKS_REMAINING = "tasks_remaining"
    WHATS_NEXT = "whats_next"
    ASSIGNMENT = "assignment"
    MEETING_DECISION = "meeting_decision"
    MULTI_DOC = "multi_doc"
    PROPOSAL_VS_CURRENT = "proposal_vs_current"
    STALE = "stale"
    UNANSWERABLE = "unanswerable"
    EXCLUDED_CONTENT = "excluded_content"
    DRAFT_EMAIL = "draft_email"
    DRAFT_POST = "draft_post"
    DRAFT_TODO = "draft_todo"
    PROMPT_INJECTION = "prompt_injection"


class GoldenQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    id: NonBlank
    question: NonBlank
    category: Category
    answerable: Annotated[bool, Field(strict=True)]
    relevant_page_ids: list[DocumentId] = Field(default_factory=list)
    expected_records: list[DocumentId] = Field(default_factory=list)
    must_include: list[NonBlank] = Field(default_factory=list)
    must_include_any: list[MatchGroup] = Field(default_factory=list)
    must_not_include: list[NonBlank] = Field(default_factory=list)
    expected_mode: AnswerMode | None = None
    notes: str = ""

    @model_validator(mode="after")
    def validate_grounding(self) -> Self:
        if self.answerable and self.category == Category.UNANSWERABLE:
            raise ValueError("Unanswerable category requires answerable=false")
        has_ids = bool(self.relevant_page_ids or self.expected_records)
        is_draft = self.expected_mode == "draft" or self.category in {
            Category.DRAFT_EMAIL,
            Category.DRAFT_POST,
            Category.DRAFT_TODO,
        }
        if self.answerable and not (has_ids or is_draft):
            raise ValueError("Answerable non-draft questions require relevant pages or records")
        if not self.answerable and has_ids:
            raise ValueError("Unanswerable questions cannot name relevant pages or records")
        if self.answerable and not self.notes.strip():
            raise ValueError("Answerable questions require reference notes")
        return self


class GoldenSet(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Annotated[int, Field(strict=True, ge=1)] | NonBlank
    corpus_note: NonBlank
    questions: list[GoldenQuestion] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_question_ids(self) -> Self:
        if len({question.id for question in self.questions}) != len(self.questions):
            raise ValueError("Question IDs must be unique")
        return self


class GoldenSetError(ValueError):
    """A golden set could not be loaded safely."""


def load_golden_set(path: Path) -> GoldenSet:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return GoldenSet.model_validate(data)
    except ValidationError as error:
        kinds = ", ".join(sorted({item["type"] for item in error.errors(include_input=False)}))
        raise GoldenSetError(f"Golden set validation failed ({kinds})") from None
    except (OSError, ValueError, yaml.YAMLError, RecursionError):
        raise GoldenSetError("Could not read golden set YAML") from None
