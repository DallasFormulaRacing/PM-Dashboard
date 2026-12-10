"""Generate and validate a grounded answer, with one citation correction attempt."""

from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from app.domain.answers import AnswerMode, AnswerResult
from app.generation.base import LLMError, LLMProvider
from app.generation.citations import resolve_citations, strip_urls
from app.generation.prompts import PackedEvidence, system_prompt, user_prompt

ABSTENTION = "I don’t have enough supporting evidence to answer this question."
_CORRECTION = (
    "Correction: Your previous answer had no valid citations. Cite only labels shown in "
    "the supplied evidence, or set has_answer=false and explain what support is missing."
)
_JSON_CORRECTION = (
    "Correction: Return only one valid JSON object with the fields and types in the schema."
)
_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "answer": {"type": "string"},
        "has_answer": {"type": "boolean"},
        "citations": {"type": "array", "items": {"type": "string"}},
        "unsupported_notes": {"type": "string", "nullable": True},
    },
    "required": ["answer", "has_answer", "citations", "unsupported_notes"],
}


class _ModelAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    answer: str
    has_answer: bool
    citations: list[str]
    unsupported_notes: str | None


async def _request_answer(system: str, user: str, llm: LLMProvider) -> _ModelAnswer:
    payload = await llm.generate_json(system, user, _SCHEMA)
    try:
        return _ModelAnswer.model_validate(payload)
    except ValidationError:
        raise LLMError(
            "Answer generation returned an invalid response", category="invalid_json",
        ) from None


async def generate_answer(
    question: str, mode: AnswerMode, packed: PackedEvidence, llm: LLMProvider,
    *, stale_after_days: int,
) -> AnswerResult:
    system = system_prompt(mode, stale_after_days=stale_after_days)
    user = user_prompt(question, packed)
    dropped: dict[str, None] = {}
    instruction = system
    for attempt in range(2):
        try:
            generated = await _request_answer(instruction, user, llm)
        except LLMError as error:
            if error.category != "invalid_json" or attempt:
                raise
            instruction = f"{system}\n\n{_JSON_CORRECTION}"
            continue
        resolved = resolve_citations(generated.answer, generated.citations, packed.evidence)
        dropped.update(dict.fromkeys(resolved.dropped_labels))
        if generated.has_answer and (not resolved.citations or not resolved.answer):
            instruction = f"{system}\n\n{_CORRECTION}"
            continue
        return AnswerResult(
            answer=resolved.answer or ABSTENTION,
            has_answer=generated.has_answer,
            mode=mode,
            citations=resolved.citations,
            unsupported_notes=strip_urls(generated.unsupported_notes)
            if generated.unsupported_notes else None,
            dropped_citation_labels=list(dropped),
        )
    return AnswerResult(
        answer=ABSTENTION, has_answer=False, mode=mode, dropped_citation_labels=list(dropped),
    )
