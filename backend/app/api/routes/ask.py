"""Grounded question answering."""

from fastapi import APIRouter

from app.api.dependencies import BoundedQuestionRoute, QuestionDep, ResourcesDep, RetrievalDep
from app.api.schemas import AskResponse
from app.services.ask import answer_question

router = APIRouter(route_class=BoundedQuestionRoute)


@router.post("/ask", response_model=AskResponse)
async def ask(
    question: QuestionDep, resources: ResourcesDep, retrieval: RetrievalDep,
) -> AskResponse:
    result = await answer_question(
        question,
        settings=resources.settings,
        session_factory=resources.session_factory,
        embedder=resources.embedder,
        llm=resources.llm,
        retrieval=retrieval,
    )
    return AskResponse(
        answer=result.answer,
        has_answer=result.has_answer,
        mode=result.mode,
        citations=result.citations,
        latency_ms=result.latency_ms,
    )
