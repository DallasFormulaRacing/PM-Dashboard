"""Synchronize the approved Notion corpus and print content-free JSON."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.services.sync import SyncReport


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--source-id", action="extend", nargs="+", help="Limit to approved pages or data sources"
    )
    parser.add_argument("--dry-run", action="store_true", help="Fetch and chunk without indexing")
    options = parser.parse_args(argv)
    if not __package__:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

    async def run() -> SyncReport:
        from app.config import get_settings
        from app.connectors.notion import NotionConnector
        from app.db.session import SessionLocal
        from app.services.sync import sync_notion

        settings = get_settings()
        embedder = None
        if not options.dry_run:
            from app.ingestion.embeddings import build_embedding_provider

            embedder = build_embedding_provider(settings)

        async with NotionConnector.from_settings(settings) as connector:
            return await sync_notion(
                connector, SessionLocal, embedder, settings,
                only_source_ids=options.source_id, dry_run=options.dry_run,
            )

    try:
        report = asyncio.run(run())
    except Exception:  # noqa: BLE001 - CLI output must exclude exception details.
        print(json.dumps({"error_categories": ["ingest_error"]}))
        return 1

    print(json.dumps(report.as_dict(), sort_keys=True))
    return int(any(source.status != "succeeded" for source in report.sources))


if __name__ == "__main__":
    raise SystemExit(main())
