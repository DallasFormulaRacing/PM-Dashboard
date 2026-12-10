"""Conservative synchronization of the approved Notion corpus."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx
from sqlalchemy.exc import SQLAlchemyError

from app.config import Settings
from app.connectors.notion import (
    NotionAPIError,
    NotionConnectorError,
    NotionIncompleteQueryError,
    NotionRecordExcludedError,
    NotionSourceNotAllowedError,
    NotionTransportError,
)
from app.db.repositories import documents, sources, sync_runs
from app.ingestion.chunking import DocumentChunker
from app.ingestion.embeddings import EmbeddingError, EmbeddingProvider
from app.ingestion.indexer import IndexingError, SessionFactory, index_document
from app.services.ingest import ChunkPreparationError, NotionPageReader, prepare_notion_page


class NotionSyncConnector(NotionPageReader, Protocol):
    async def list_notion_pages(self, data_source_id: str) -> list[dict[str, Any]]: ...


class SyncPersistenceError(RuntimeError):
    """A registry or audit write failed."""


RunStatus = Literal["succeeded", "partial", "failed"]
PageStatus = Literal["updated", "skipped", "failed"]


@dataclass(frozen=True)
class _PageResult:
    status: PageStatus
    error: str | None = None
    embedded: int = 0
    reused: int = 0


@dataclass(frozen=True)
class SourceReport:
    source_id: str
    source_type: Literal["page", "data_source"]
    status: RunStatus
    documents_seen: int = 0
    documents_updated: int = 0
    documents_skipped: int = 0
    documents_failed: int = 0
    embedded: int = 0
    reused: int = 0
    error_categories: tuple[str, ...] = ()


@dataclass(frozen=True)
class SyncReport:
    dry_run: bool
    sources: tuple[SourceReport, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "sources": [asdict(source) for source in self.sources],
            "documents_seen": sum(source.documents_seen for source in self.sources),
            "documents_updated": sum(source.documents_updated for source in self.sources),
            "documents_skipped": sum(source.documents_skipped for source in self.sources),
            "documents_failed": sum(source.documents_failed for source in self.sources),
            "embedded": sum(source.embedded for source in self.sources),
            "reused": sum(source.reused for source in self.sources),
        }


def _source_report(source: sources.NotionSource, pages: list[_PageResult]) -> SourceReport:
    updated = sum(page.status == "updated" for page in pages)
    skipped = sum(page.status == "skipped" for page in pages)
    failed = sum(page.status == "failed" for page in pages)
    status: RunStatus = "succeeded"
    if failed:
        status = "partial" if updated or skipped else "failed"
    return SourceReport(
        source_id=source.external_id,
        source_type=source.source_type,
        status=status,
        documents_seen=len(pages),
        documents_updated=updated,
        documents_skipped=skipped,
        documents_failed=failed,
        embedded=sum(page.embedded for page in pages),
        reused=sum(page.reused for page in pages),
        error_categories=tuple(sorted({page.error for page in pages if page.error})),
    )


def _change_page_status(
    session_factory: SessionFactory,
    page_id: str,
    status: Literal["deleted", "stale"],
    dry_run: bool,
) -> _PageResult:
    if not dry_run:
        try:
            with session_factory() as session, session.begin():
                documents.lock_document(session, "notion", page_id)
                documents.mark_status(session, "notion", page_id, status)
        except SQLAlchemyError:
            return _PageResult("failed", "persistence_error")
    return _PageResult("skipped")


async def _sync_page(
    connector: NotionSyncConnector,
    session_factory: SessionFactory,
    embedder: EmbeddingProvider | None,
    chunker: DocumentChunker,
    page_id: str,
    registry_id: int | None,
) -> _PageResult:
    dry_run = registry_id is None
    try:
        document, chunks = await prepare_notion_page(connector, chunker, page_id)
    except (NotionRecordExcludedError, NotionSourceNotAllowedError):
        return _change_page_status(session_factory, page_id, "stale", dry_run)
    except NotionAPIError as error:
        if error.status_code == 404:
            return _change_page_status(session_factory, page_id, "deleted", dry_run)
        if error.status_code in (401, 403):
            return _change_page_status(session_factory, page_id, "stale", dry_run)
        return _PageResult("failed", "notion_api_error")
    except (NotionTransportError, httpx.RequestError):
        return _PageResult("failed", "transport_error")
    except ChunkPreparationError:
        return _PageResult("failed", "chunking_error")
    except (NotionConnectorError, ValueError):
        return _PageResult("failed", "extraction_error")

    if registry_id is None or embedder is None:
        return _PageResult("skipped")
    try:
        result = await index_document(session_factory, embedder, document, chunks, registry_id)
    except EmbeddingError:
        return _PageResult("failed", "embedding_error")
    except IndexingError:
        return _PageResult("failed", "indexing_error")
    return _PageResult(
        "updated" if result.status == "indexed" else "skipped",
        embedded=result.embedded,
        reused=result.reused,
    )


async def _query_source(
    connector: NotionSyncConnector,
    session_factory: SessionFactory,
    source_id: str,
    *,
    registry_id: int | None,
) -> tuple[set[str], str | None]:
    try:
        rows = await connector.list_notion_pages(source_id)
        return {sources.canonical_notion_id(row["id"]) for row in rows}, None
    except NotionAPIError as error:
        if error.status_code not in (403, 404):
            return set(), "query_error"
        if registry_id is not None:
            status = "deleted" if error.status_code == 404 else "stale"
            with session_factory() as session, session.begin():
                documents.mark_data_source_status(
                    session, "notion", source_id, registry_id, status
                )
        return set(), "source_access_lost"
    except NotionIncompleteQueryError:
        return set(), "incomplete_query"
    except (NotionTransportError, httpx.RequestError):
        return set(), "transport_error"
    except (NotionConnectorError, KeyError, TypeError, ValueError):
        return set(), "query_error"


async def _sync_source(
    connector: NotionSyncConnector,
    session_factory: SessionFactory,
    embedder: EmbeddingProvider | None,
    chunker: DocumentChunker,
    source: sources.NotionSource,
    registry_id: int | None,
    started_at: datetime,
) -> SourceReport:
    page_ids = {source.external_id}
    if source.source_type == "data_source":
        page_ids, error = await _query_source(
            connector, session_factory, source.external_id, registry_id=registry_id
        )
        if error is not None:
            return SourceReport(
                source.external_id, source.source_type, "failed", error_categories=(error,)
            )

    results: list[_PageResult] = []
    for page_id in sorted(page_ids):
        try:
            result = await _sync_page(
                connector, session_factory, embedder, chunker, page_id, registry_id
            )
        except Exception:  # noqa: BLE001 - errors can contain document content.
            result = _PageResult("failed", "unexpected_error")
        results.append(result)
    report = _source_report(source, results)
    if registry_id is not None and source.source_type == "data_source":
        try:
            with session_factory() as session, session.begin():
                documents.mark_unseen_deleted(
                    session, "notion", source.external_id, page_ids, indexed_before=started_at
                )
        except SQLAlchemyError:
            status = "partial" if report.documents_updated or report.documents_skipped else "failed"
            report = replace(
                report,
                status=status,
                error_categories=tuple(sorted({*report.error_categories, "reconciliation_error"})),
            )
    return report


async def sync_notion(
    connector: NotionSyncConnector,
    session_factory: SessionFactory,
    embedder: EmbeddingProvider | None,
    settings: Settings,
    *,
    only_source_ids: Iterable[str] | None = None,
    dry_run: bool = False,
) -> SyncReport:
    approved = tuple(sources.notion_sources(settings))
    if only_source_ids is not None:
        selected = {sources.canonical_notion_id(value) for value in only_source_ids}
        if selected - {source.external_id for source in approved}:
            raise ValueError("Requested Notion source is not allowlisted")
        approved = tuple(source for source in approved if source.external_id in selected)
    if not dry_run and embedder is None:
        raise ValueError("An embedding provider is required for indexing")

    registry_ids: dict[str, int] = {}
    if not dry_run:
        try:
            with session_factory() as session, session.begin():
                registry_ids = sources.sync_registry(session, settings)
                documents.mark_disabled_sources_stale(session, "notion")
        except SQLAlchemyError:
            raise SyncPersistenceError("Source registry synchronization failed") from None

    if not approved:
        return SyncReport(dry_run, ())
    chunker = DocumentChunker()
    reports: list[SourceReport] = []
    for source in approved:
        started_at = datetime.now(UTC)
        registry_id = registry_ids.get(source.external_id)
        try:
            report = await _sync_source(
                connector, session_factory, embedder, chunker, source, registry_id, started_at
            )
        except Exception:  # noqa: BLE001 - errors can contain document content.
            report = SourceReport(
                source.external_id, source.source_type, "failed",
                error_categories=("unexpected_error",),
            )
        reports.append(report)
        if registry_id is not None:
            try:
                with session_factory() as session, session.begin():
                    sync_runs.record_sync_run(
                        session,
                        source="notion",
                        source_registry_id=registry_id,
                        started_at=started_at,
                        finished_at=datetime.now(UTC),
                        status=report.status,
                        documents_seen=report.documents_seen,
                        documents_updated=report.documents_updated,
                        documents_skipped=report.documents_skipped,
                        documents_failed=report.documents_failed,
                        error_categories=report.error_categories,
                    )
            except SQLAlchemyError:
                raise SyncPersistenceError("Sync audit write failed") from None
    return SyncReport(dry_run, tuple(reports))
