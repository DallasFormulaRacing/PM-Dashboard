"""Dry-run and content-free synchronization report coverage."""

import asyncio
import json
from contextlib import asynccontextmanager
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from app.config import Settings
from app.connectors.notion import NotionResponseError
from app.domain.documents import DocumentSection, NormalizedDocument
from app.services.sync import sync_notion
from scripts.ingest_notion import main


class DryRunConnector:
    def __init__(self, failed_id: str, successful_id: str) -> None:
        self.failed_id = failed_id
        self.successful_id = successful_id
        self.queried: list[str] = []

    async def list_notion_pages(self, data_source_id: str) -> list[dict[str, str]]:
        self.queried.append(data_source_id)
        return [{"id": self.failed_id}, {"id": self.successful_id}]

    async def fetch_and_normalize_page(self, page_id: str) -> NormalizedDocument:
        if page_id == self.failed_id:
            raise NotionResponseError("private error detail")
        return NormalizedDocument(
            source="notion", external_id=page_id, title="private title",
            sections=[DocumentSection(text="private body")],
        )


def _no_session() -> Session:
    pytest.fail("Dry-run must not open a database session")


def test_dry_run_scopes_fetches_and_reports_counts_without_content() -> None:
    source_id, other_source, failed_id, successful_id = (str(uuid4()) for _ in range(4))
    settings = Settings(
        _env_file=None,
        NOTION_ALLOWED_PAGE_IDS=[],
        NOTION_ALLOWED_DATA_SOURCE_IDS=[source_id, other_source],
        NOTION_SOURCE_POLICIES={},
    )
    connector = DryRunConnector(failed_id, successful_id)
    report = asyncio.run(sync_notion(
        connector, _no_session, None, settings,
        only_source_ids=[source_id.replace("-", "").upper()], dry_run=True,
    ))
    assert connector.queried == [source_id]
    assert report.dry_run
    assert len(report.sources) == 1
    assert report.sources[0].status == "partial"
    assert report.as_dict()["documents_seen"] == 2
    assert report.as_dict()["documents_updated"] == 0
    assert report.as_dict()["documents_skipped"] == 1
    assert report.as_dict()["documents_failed"] == 1
    assert report.as_dict()["embedded"] == 0
    assert report.as_dict()["reused"] == 0
    assert report.sources[0].error_categories == ("extraction_error",)
    assert "private" not in json.dumps(report.as_dict())


def test_unapproved_selection_fails_before_fetching() -> None:
    connector = DryRunConnector(str(uuid4()), str(uuid4()))
    settings = Settings(
        _env_file=None, NOTION_ALLOWED_PAGE_IDS=[], NOTION_ALLOWED_DATA_SOURCE_IDS=[],
        NOTION_SOURCE_POLICIES={},
    )
    with pytest.raises(ValueError, match="not allowlisted"):
        asyncio.run(sync_notion(
            connector, _no_session, None, settings, only_source_ids=[str(uuid4())], dry_run=True
        ))
    assert connector.queried == []


def test_cli_dry_run_prints_json_without_building_an_embedder(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app import config
    from app.connectors.notion import NotionConnector
    from app.db import session as db_session
    from app.ingestion import embeddings

    source_id, other_source, failed_id, successful_id = (str(uuid4()) for _ in range(4))
    settings = Settings(
        _env_file=None,
        NOTION_ALLOWED_PAGE_IDS=[],
        NOTION_ALLOWED_DATA_SOURCE_IDS=[source_id, other_source],
        NOTION_SOURCE_POLICIES={},
    )
    connector = DryRunConnector(failed_id, successful_id)

    @asynccontextmanager
    async def fake_connector(received_settings: Settings):
        assert received_settings is settings
        yield connector

    def unexpected_provider(_settings: Settings) -> None:
        pytest.fail("Dry-run must not build an embedding provider")

    monkeypatch.setattr(config, "get_settings", lambda: settings)
    monkeypatch.setattr(NotionConnector, "from_settings", fake_connector)
    monkeypatch.setattr(db_session, "SessionLocal", _no_session)
    monkeypatch.setattr(embeddings, "build_embedding_provider", unexpected_provider, raising=False)

    assert main(["--dry-run", "--source-id", source_id]) == 1
    captured = capsys.readouterr()
    output = json.loads(captured.out)
    assert connector.queried == [source_id]
    assert output["documents_seen"] == 2
    assert output["sources"][0]["error_categories"] == ["extraction_error"]
    assert "private" not in captured.out + captured.err
