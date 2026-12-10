"""Approved Notion source registry persistence."""

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sqlalchemy import func, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import SourceRegistry


@dataclass(frozen=True)
class NotionSource:
    external_id: str
    source_type: Literal["page", "data_source"]


def canonical_notion_id(value: str) -> str:
    try:
        return str(UUID(value.strip()))
    except (AttributeError, ValueError):
        raise ValueError("Invalid Notion source or page ID") from None


def notion_sources(settings: Settings) -> Iterator[NotionSource]:
    # Process data sources first so a page also enabled directly can still be fetched last.
    data_source_ids = {
        canonical_notion_id(value) for value in settings.notion_allowed_data_source_ids
    }
    page_ids = {canonical_notion_id(value) for value in settings.notion_allowed_page_ids}
    if data_source_ids & page_ids:
        raise ValueError("A Notion ID cannot be both a page and a data source")
    for external_id in sorted(data_source_ids):
        yield NotionSource(external_id, "data_source")
    for external_id in sorted(page_ids):
        yield NotionSource(external_id, "page")


def sync_registry(session: Session, settings: Settings) -> dict[str, int]:
    """Apply the full Notion allowlist inside the caller's transaction."""

    policies = {
        canonical_notion_id(key): value.model_dump(mode="json")
        for key, value in settings.notion_source_policies.items()
    }
    entries = sorted(notion_sources(settings), key=lambda source: source.external_id)
    registry_ids: dict[str, int] = {}
    if entries:
        statement = insert(SourceRegistry).values([
            {
                "source": "notion",
                "external_id": entry.external_id,
                "source_type": entry.source_type,
                "is_enabled": True,
                "inclusion_policy": policies.get(entry.external_id, {}),
            }
            for entry in entries
        ])
        upsert = statement.on_conflict_do_update(
            index_elements=[SourceRegistry.source, SourceRegistry.external_id],
            set_={
                "source_type": statement.excluded.source_type,
                "is_enabled": True,
                "inclusion_policy": statement.excluded.inclusion_policy,
                "updated_at": func.now(),
            },
        ).returning(SourceRegistry.external_id, SourceRegistry.id)
        registry_ids = {external_id: row_id for external_id, row_id in session.execute(upsert)}

    session.execute(
        update(SourceRegistry)
        .where(
            SourceRegistry.source == "notion",
            SourceRegistry.is_enabled.is_(True),
            SourceRegistry.external_id.not_in(registry_ids),
        )
        .values(is_enabled=False, updated_at=func.now())
    )
    return registry_ids
