"""Protected listing of active indexed documents."""

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api.dependencies import ResourcesDep, require_admin
from app.api.schemas import ActiveDocument
from app.db.models import Document
from app.services.ask import AskUnavailableError

router = APIRouter()


@router.get(
    "/documents", response_model=list[ActiveDocument], dependencies=[Depends(require_admin)],
)
def documents(resources: ResourcesDep) -> list[ActiveDocument]:
    statement = (
        select(
            Document.id,
            Document.title,
            Document.source_url.label("url"),
            Document.document_kind.label("kind"),
            Document.record_status,
            Document.data_source_id,
            Document.last_modified,
        )
        .where(Document.status == "active")
        .order_by(Document.id)
    )
    try:
        with resources.session_factory() as session:
            return [
                ActiveDocument.model_validate(row)
                for row in session.execute(statement).mappings()
            ]
    except SQLAlchemyError:
        raise AskUnavailableError("RAG database unavailable") from None
