"""Evaluate retrieval and grounded answers against a JSON-reportable YAML golden set."""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.domain.answers import AnswerResult
from app.domain.evidence import RetrievedChunk
from app.evaluation.judge import fingerprint
from app.evaluation.report import compare_runs
from app.evaluation.runner import (
    LOCAL_EVAL,
    Answer,
    AnswerCacheEntry,
    Retrieval,
    RetrievalMode,
    RunOptions,
    default_run_directory,
    run_evaluation,
)
from app.evaluation.schema import GoldenSetError, load_golden_set
from app.generation.base import LLMProvider, build_llm_provider
from app.ingestion.embeddings import build_embedding_provider
from app.retrieval.base import RetrievalFilters, RouteDecision


@dataclass(frozen=True)
class _MeasuredRetrieval:
    """Serve the measured route and chunks to the normal answer service."""

    snapshot: Retrieval

    async def route(self, question: str) -> RouteDecision:
        return self.snapshot.route

    async def retrieve(
        self,
        question: str,
        decision: RouteDecision,
        *,
        mode: str | None = None,
    ) -> list[RetrievedChunk]:
        return self.snapshot.chunks

    async def status_counts(self, filters: RetrievalFilters) -> dict[str, int]:
        return self.snapshot.status_counts or {}


class _MeasuredAnswerModel:
    """Track which model generated this answer while sharing the provider's rate limiter."""

    def __init__(self, llm: LLMProvider) -> None:
        self._llm = llm
        self.model = llm.model
        self.last_model_used: str | None = None

    async def generate_json(
        self,
        system: str,
        user: str,
        schema: dict[str, Any],
        *,
        temperature: float = 0.0,
        model: str | None = None,
    ) -> dict[str, Any]:
        response = await self._llm.generate_json(
            system,
            user,
            schema,
            temperature=temperature,
            model=model,
        )
        self.last_model_used = getattr(self._llm, "last_model_used", None) or model or self.model
        return response


def _prompt_version() -> str:
    app = Path(__file__).resolve().parents[1] / "app"
    files = (
        "generation/prompts.py",
        "generation/answer.py",
        "generation/citations.py",
        "generation/base.py",
        "services/ask.py",
    )
    return fingerprint([sha256((app / path).read_bytes()).hexdigest() for path in files])


async def _run(options: argparse.Namespace) -> tuple[dict[str, Any], Path]:
    golden = load_golden_set(options.set)

    from app.retrieval.pipeline import build_retrieval_pipeline
    from app.retrieval.router import QueryRouter, load_project_catalog

    settings = Settings()
    mode: RetrievalMode = options.mode or settings.retrieval_mode
    llm = build_llm_provider(settings)
    embedder = build_embedding_provider(settings)
    settings = settings.model_copy(
        update={
            "embedding_model": embedder.model,
            "llm_model": llm.model,
        }
    )
    engine = create_engine(
        settings.sqlalchemy_database_url, hide_parameters=True, pool_pre_ping=True
    )
    sessions = sessionmaker(bind=engine)
    try:
        with sessions() as session:
            catalog = load_project_catalog(session)
        pipeline = build_retrieval_pipeline(
            settings,
            session_factory=sessions,
            embedder=embedder,
            llm=llm,
        )
        force_fallback = options.route_fallback or options.retrieval_only
        fallback_router = QueryRouter(llm, settings, catalog) if force_fallback else None

        async def route(question: str) -> RouteDecision:
            async with asyncio.timeout(settings.model_request_timeout_seconds):
                if fallback_router is not None:
                    return fallback_router._fallback(question)
                return await pipeline.route(question)

        async def retrieve(
            question: str,
            decision: RouteDecision,
            retrieval_mode: RetrievalMode,
        ) -> Retrieval:
            async with asyncio.timeout(settings.model_request_timeout_seconds):
                chunks = await pipeline.retrieve(question, decision, mode=retrieval_mode)
                counts = (
                    await pipeline.status_counts(decision.filters)
                    if chunks and decision.mode == "listing" and not options.retrieval_only
                    else None
                )
                return Retrieval(decision, chunks, counts)

        answer: Answer | None = None
        prompt_version = "retrieval_only"
        if not options.retrieval_only:
            from app.services.ask import answer_question

            prompt_version = _prompt_version()

            async def generate(question: str, retrieval: Retrieval) -> AnswerCacheEntry:
                model = _MeasuredAnswerModel(llm)
                response: AnswerResult = await answer_question(
                    question,
                    settings=settings,
                    session_factory=sessions,
                    embedder=embedder,
                    llm=model,
                    retrieval=_MeasuredRetrieval(retrieval),
                )
                return AnswerCacheEntry(response=response, model_used=model.last_model_used)

            answer = generate

        out = options.out or default_run_directory(mode)
        results = await run_evaluation(
            golden,
            settings,
            sessions,
            RunOptions(
                mode=mode,
                prompt_version=prompt_version,
                out=out,
                cache_dir=None if options.no_cache else LOCAL_EVAL / "cache",
                retrieval_only=options.retrieval_only,
                no_judge=options.no_judge,
                limit=options.limit,
                ids=tuple(value.strip() for value in options.ids.split(",")) if options.ids else (),
                route_fallback=force_fallback,
                route_catalog_hash=fingerprint(catalog),
            ),
            route=route,
            retrieve=retrieve,
            answer=answer,
            judge_provider=llm,
        )
        return results, out
    finally:
        engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--set", type=Path)
    parser.add_argument("--mode", choices=("dense", "hybrid", "hybrid_listing"))
    parser.add_argument("--retrieval-only", action="store_true")
    parser.add_argument("--route-fallback", action="store_true", help="Use keyword routing")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--ids", help="Comma-separated question IDs")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("FIRST", "SECOND"))
    options = parser.parse_args(argv)
    if options.compare:
        try:
            print(compare_runs(*options.compare))
        except (OSError, ValueError, KeyError, TypeError):
            print("Could not compare evaluation runs", file=sys.stderr)
            return 2
        return 0
    if options.set is None:
        parser.error("--set is required unless comparing existing runs")
    if options.limit is not None and options.limit < 1:
        parser.error("--limit must be positive")
    try:
        results, out = asyncio.run(_run(options))
    except GoldenSetError as error:
        print(error, file=sys.stderr)
        return 2
    except ImportError:
        print("Evaluation requires the retrieval and answer workstreams", file=sys.stderr)
        return 2
    except FileExistsError:
        print("Evaluation artifacts already exist in the output directory", file=sys.stderr)
        return 2
    except Exception:  # noqa: BLE001 - CLI errors must omit private prompts and credentials.
        print(
            "Evaluation could not complete. Check the set, database and provider configuration.",
            file=sys.stderr,
        )
        return 2
    rows = results["questions"]
    errors = sum(bool(row["errors"]) for row in rows)
    flagged = len(results["failures"])
    print(f"Evaluated {len(rows)} questions with {flagged} flagged and {errors} errors")
    print(f"Results written to {out}")
    return 2 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
