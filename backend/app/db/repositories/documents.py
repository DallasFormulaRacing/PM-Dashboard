"""Document lookup, metadata projection, and lifecycle persistence."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import JsonValue
from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.db.models import Document, SourceRegistry
from app.domain.documents import DocumentSource, NormalizedDocument


def get_document(session: Session, source: DocumentSource, external_id: str) -> Document | None:
    return session.scalar(
        select(Document).where(Document.source == source, Document.external_id == external_id)
    )


def list_active_documents(
    session: Session, source: DocumentSource, *, data_source_id: str | None = None
) -> list[Document]:
    statement = select(Document).where(Document.source == source, Document.status == "active")
    if data_source_id is not None:
        statement = statement.where(Document.data_source_id == data_source_id)
    return list(session.scalars(statement.order_by(Document.id)))


def mark_status(
    session: Session,
    source: DocumentSource,
    external_id: str,
    status: Literal["stale", "deleted"],
    *,
    active_only: bool = False,
) -> None:
    statement = update(Document).where(
        Document.source == source, Document.external_id == external_id
    )
    if active_only:
        statement = statement.where(Document.status == "active")
    session.execute(statement.values(status=status))


def mark_data_source_status(
    session: Session,
    source: DocumentSource,
    data_source_id: str,
    source_registry_id: int,
    status: Literal["stale", "deleted"],
) -> None:
    session.execute(
        update(Document)
        .where(
            Document.source == source,
            Document.status == "active",
            or_(
                Document.data_source_id == data_source_id,
                Document.approved_via_source_id == source_registry_id,
            ),
        )
        .values(status=status)
    )


def mark_unseen_deleted(
    session: Session,
    source: DocumentSource,
    data_source_id: str,
    seen_ids: set[str],
    *,
    indexed_before: datetime,
) -> None:
    session.execute(
        update(Document)
        .where(
            Document.source == source,
            Document.data_source_id == data_source_id,
            Document.status == "active",
            Document.indexed_at <= indexed_before,
            Document.external_id.not_in(seen_ids),
        )
        .values(status="deleted")
    )


def mark_disabled_sources_stale(session: Session, source: DocumentSource) -> None:
    disabled_ids = select(SourceRegistry.id).where(
        SourceRegistry.source == source, SourceRegistry.is_enabled.is_(False)
    )
    session.execute(
        update(Document)
        .where(
            Document.source == source,
            Document.status == "active",
            Document.approved_via_source_id.in_(disabled_ids),
        )
        .values(status="stale")
    )


def lock_document(session: Session, source: DocumentSource, external_id: str) -> None:
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:source || ':' || :external_id, 0))"),
        {"source": source, "external_id": external_id},
    )


def _optional_text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def _due_date(properties: dict[str, JsonValue], document_kind: str | None) -> date | None:
    if document_kind == "meeting_note":
        return None
    fields = ("due_date", "end_date")
    if document_kind in ("task", "project", "timeline_item"):
        fields += ("date",)
    for field in fields:
        value = properties.get(field)
        if not isinstance(value, dict):
            continue
        start = value.get("start")
        if field == "date":
            start = value.get("end") or start
        if isinstance(start, str):
            try:
                return date.fromisoformat(start)
            except ValueError:
                try:
                    return datetime.fromisoformat(start).date()
                except ValueError:
                    continue
    return None


def _search_fields(metadata: dict[str, JsonValue]) -> dict[str, Any]:
    properties = metadata.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    assignees = properties.get("assignees")
    names = []
    if isinstance(assignees, list):
        for assignee in assignees:
            if isinstance(assignee, dict) and isinstance(name := assignee.get("name"), str):
                names.append(name)
    path = metadata.get("ancestor_path")
    document_kind = _optional_text(metadata.get("document_kind"))
    record_state = _optional_text(metadata.get("record_state"))
    return {
        "document_kind": document_kind,
        "record_status": _optional_text(metadata.get("record_status")),
        "record_state": record_state if record_state in ("open", "completed") else None,
        "data_source_id": _optional_text(metadata.get("data_source_id")),
        "ancestor_path": [part for part in path if isinstance(part, str)]
        if isinstance(path, list) else [],
        "due_date": _due_date(properties, document_kind),
        "assignee_names": names,
    }


def upsert_document(
    session: Session,
    document: NormalizedDocument,
    approved_via_source_id: int,
    content_hash: str,
    chunking_version: str,
    embedding_model: str,
    visibility: str,
) -> int:
    table = Document.__table__
    statement = insert(table).values(
        source=document.source,
        external_id=document.external_id,
        approved_via_source_id=approved_via_source_id,
        title=document.title,
        source_url=document.source_url,
        source_version=document.source_version,
        last_modified=document.modified_at,
        content_hash=content_hash,
        indexed_at=func.now(),
        status="active",
        visibility=visibility,
        metadata=document.metadata,
        chunking_version=chunking_version,
        embedding_model=embedding_model,
        **_search_fields(document.metadata),
    )
    fields = dict(statement.excluded)
    for column in ("id", "source", "external_id", "mime_type"):
        del fields[column]
    # Retain any restriction already set directly on the document.
    fields["visibility"] = case(
        (table.c.visibility == "restricted", table.c.visibility),
        else_=statement.excluded.visibility,
    )
    upsert = statement.on_conflict_do_update(
        index_elements=[table.c.source, table.c.external_id], set_=fields
    ).returning(table.c.id)
    return session.execute(upsert).scalar_one()
