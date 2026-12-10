"""Check database connectivity and the installed pgvector extension."""

from fastapi import APIRouter, Response
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import ResourcesDep
from app.api.schemas import HealthResponse

router = APIRouter()


@router.get("/health", response_model=HealthResponse)
def health(response: Response, resources: ResourcesDep) -> HealthResponse:
    try:
        with resources.session_factory() as session:
            version = session.scalar(
                text("SELECT extversion FROM pg_extension WHERE extname = :extension"),
                {"extension": "vector"},
            )
    except SQLAlchemyError:
        response.status_code = 503
        return HealthResponse(status="unavailable", database="unavailable", pgvector=None)

    if version is None:
        response.status_code = 503
        return HealthResponse(status="unavailable", database="ok", pgvector=None)
    return HealthResponse(status="ok", database="ok", pgvector=version)
