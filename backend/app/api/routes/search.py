"""Protected retrieval diagnostics."""

from fastapi import APIRouter, Depends

from app.api.dependencies import (
    BoundedQuestionRoute,
    QuestionDep,
    ResourcesDep,
    RetrievalDep,
    require_admin,
)
from app.api.schemas import SearchChunk
from app.services.ask import service_deadline

router = APIRouter(route_class=BoundedQuestionRoute)


@router.post("/search", response_model=list[SearchChunk], dependencies=[Depends(require_admin)])
async def search(
    question: QuestionDep, resources: ResourcesDep, retrieval: RetrievalDep,
) -> list[SearchChunk]:
    async with service_deadline(resources.settings):
        decision = await retrieval.route(question)
        chunks = await retrieval.retrieve(question, decision)
    return [
        SearchChunk(
            chunk_id=chunk.chunk_id,
            document_id=chunk.document_id,
            title=chunk.title,
            url=chunk.source_url,
            ranks=chunk.ranks,
            score=chunk.score,
            snippet=chunk.content[:300],
        )
        for chunk in chunks
    ]
