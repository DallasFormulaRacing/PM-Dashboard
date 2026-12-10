"""Synchronization run persistence."""

from datetime import datetime
from typing import Literal

from sqlalchemy.orm import Session

from app.db.models import SyncRun
from app.domain.documents import DocumentSource


def record_sync_run(
    session: Session,
    *,
    source: DocumentSource,
    source_registry_id: int,
    started_at: datetime,
    finished_at: datetime,
    status: Literal["succeeded", "partial", "failed"],
    documents_seen: int,
    documents_updated: int,
    documents_skipped: int,
    documents_failed: int,
    error_categories: tuple[str, ...],
) -> None:
    session.add(SyncRun(
        source=source,
        source_registry_id=source_registry_id,
        started_at=started_at,
        finished_at=finished_at,
        status=status,
        documents_seen=documents_seen,
        documents_updated=documents_updated,
        documents_skipped=documents_skipped,
        documents_failed=documents_failed,
        error_summary=",".join(error_categories) or None,
    ))
