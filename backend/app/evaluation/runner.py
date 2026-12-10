"""Run a golden set through injected serving callables and write local artifacts."""

import json
import os
import subprocess
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import perf_counter
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.config import Settings
from app.db.models import Chunk, Document, SourceRegistry
from app.domain.answers import AnswerResult
from app.domain.evidence import Evidence, RetrievedChunk
from app.evaluation.judge import (
    JUDGE_PROMPT_VERSION,
    fingerprint,
    judge_answer,
    read_cache,
    write_cache,
)
from app.evaluation.metrics import (
    MetricValues,
    aggregate_with_counts,
    answer_metrics,
    retrieval_metrics,
    valid_citation,
)
from app.evaluation.report import render_report
from app.evaluation.schema import GoldenQuestion, GoldenSet
from app.generation.base import LLMProvider
from app.generation.prompts import render_evidence
from app.ingestion.chunking import DocumentChunker
from app.ingestion.indexer import SessionFactory
from app.retrieval.base import RouteDecision
from app.retrieval.router import ROUTER_PROMPT_VERSION

RetrievalMode = Literal["dense", "hybrid", "hybrid_listing"]
LOCAL_EVAL = Path(__file__).resolve().parents[2] / ".local" / "eval"


@dataclass(frozen=True)
class Retrieval:
    route: RouteDecision
    chunks: list[RetrievedChunk]
    status_counts: dict[str, int] | None = None


class AnswerCacheEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    response: AnswerResult
    model_used: str | None


Route = Callable[[str], Awaitable[RouteDecision]]
Retrieve = Callable[[str, RouteDecision, RetrievalMode], Awaitable[Retrieval]]
Answer = Callable[[str, Retrieval], Awaitable[AnswerCacheEntry]]


@dataclass(frozen=True)
class RunOptions:
    mode: RetrievalMode
    prompt_version: str
    out: Path | None = None
    cache_dir: Path | None = LOCAL_EVAL / "cache"
    retrieval_only: bool = False
    no_judge: bool = False
    limit: int | None = None
    ids: tuple[str, ...] = ()
    route_catalog_hash: str | None = None
    route_fallback: bool = False


def _select_questions(golden: GoldenSet, options: RunOptions) -> list[GoldenQuestion]:
    selected = set(options.ids)
    if selected.difference(question.id for question in golden.questions):
        raise ValueError("Requested question IDs are absent from the golden set")
    if options.limit is not None and options.limit < 1:
        raise ValueError("Limit must be positive")
    questions = [q for q in golden.questions if not selected or q.id in selected]
    return questions[: options.limit]


def default_run_directory(mode: RetrievalMode) -> Path:
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    return LOCAL_EVAL / "runs" / f"{timestamp}-{mode}"


def _git_config() -> dict[str, str | bool | None]:
    def git(*args: str) -> str | None:
        try:
            return subprocess.check_output(
                ["git", *args],
                cwd=LOCAL_EVAL.parents[2],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            return None

    status = git("status", "--porcelain")
    return {
        "git_sha": git("rev-parse", "HEAD"),
        "git_dirty": bool(status) if status is not None else None,
    }


def _run_config(
    sessions: SessionFactory,
    settings: Settings,
    golden: GoldenSet,
    options: RunOptions,
) -> dict[str, Any]:
    with sessions() as session:
        servable = (
            select(
                Document.id, Document.external_id, Document.content_hash, Document.chunking_version
            )
            .join(SourceRegistry, Document.approved_via_source_id == SourceRegistry.id)
            .where(
                Document.status == "active",
                Document.visibility == "shared",
                SourceRegistry.is_enabled.is_(True),
                SourceRegistry.visibility == "shared",
            )
            .cte()
        )
        rows = session.execute(
            select(servable, Chunk.embedding_model)
            .outerjoin(Chunk, Chunk.document_id == servable.c.id)
            .distinct()
        ).all()
    return {
        "mode": options.mode,
        "top_k": settings.retrieval_top_k,
        "retrieval_candidates": settings.retrieval_candidates,
        "rrf_k": settings.rrf_k,
        "max_chunks_per_document": settings.max_chunks_per_document,
        "listing_max_records": settings.listing_max_records,
        "evidence_token_budget": settings.evidence_token_budget,
        "stale_after_days": settings.stale_after_days,
        "llm_provider": settings.llm_provider,
        "llm_model": settings.llm_model,
        "llm_fallback_models": settings.llm_fallback_models,
        "llm_router_model": settings.llm_router_model,
        "llm_judge_model": settings.llm_judge_model,
        "prompt_version": options.prompt_version,
        "judge_prompt_version": JUDGE_PROMPT_VERSION,
        "chunking_version": DocumentChunker.version,
        "indexed_chunking_versions": sorted(
            {row.chunking_version for row in rows if row.chunking_version}
        ),
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.embedding_model,
        "indexed_embedding_models": sorted(
            {row.embedding_model for row in rows if row.embedding_model}
        ),
        "embedding_dimensions": settings.embedding_dimensions,
        "corpus_snapshot": fingerprint(
            sorted({row.id: (row.external_id, row.content_hash) for row in rows}.values())
        ),
        "golden_version": golden.version,
        "golden_sha256": fingerprint(golden.model_dump(mode="json")),
        "corpus_note": golden.corpus_note,
        "retrieval_only": options.retrieval_only,
        "route_fallback": options.route_fallback,
        "route_catalog_hash": options.route_catalog_hash,
        "judge_enabled": not options.retrieval_only and not options.no_judge,
        "cache_enabled": options.cache_dir is not None,
        **_git_config(),
    }


def _elapsed(start: float) -> float:
    return (perf_counter() - start) * 1000


def _retrieval_diagnostics(chunks: list[RetrievedChunk]) -> list[dict[str, Any]]:
    return [
        {
            "rank": rank,
            **chunk.model_dump(
                include={"chunk_id", "document_id", "external_id", "ranks", "score"}
            ),
        }
        for rank, chunk in enumerate(chunks, 1)
    ]


def _response_cache_path(
    question: str,
    evidence: Retrieval,
    settings: Settings,
    options: RunOptions,
) -> Path | None:
    if options.cache_dir is None:
        return None
    cutoff = datetime.now(UTC) - timedelta(days=settings.stale_after_days)
    edited = [chunk.last_modified for chunk in evidence.chunks]
    evidence_hash = fingerprint(
        {
            "route": evidence.route.model_dump(mode="json"),
            "chunks": [
                chunk.model_dump(mode="json", exclude={"score", "ranks"})
                for chunk in evidence.chunks
            ],
            "stale": [
                stamp is not None
                and (stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)) < cutoff
                for stamp in edited
            ],
            "status_counts": evidence.status_counts,
        }
    )
    key = fingerprint(
        [
            question,
            evidence_hash,
            settings.llm_model,
            options.prompt_version,
            settings.llm_provider,
            settings.llm_fallback_models,
            settings.evidence_token_budget,
            settings.stale_after_days,
        ]
    )
    return options.cache_dir / "responses" / f"{key}.json"


async def _route_question(
    question: str,
    route: Route,
    settings: Settings,
    options: RunOptions,
) -> tuple[RouteDecision, bool]:
    path = None
    if options.cache_dir is not None and options.route_catalog_hash is not None:
        key = fingerprint(
            [
                question,
                settings.llm_router_model,
                ROUTER_PROMPT_VERSION,
                datetime.now(UTC).date().isoformat(),
                options.route_catalog_hash,
                options.route_fallback,
            ]
        )
        path = options.cache_dir / "routes" / f"{key}.json"
    if cached := read_cache(path, RouteDecision):
        return cached, True
    decision = await route(question)
    write_cache(path, decision)
    return decision, False


def _error_scores(
    question: GoldenQuestion,
    options: RunOptions,
    metrics: MetricValues,
) -> None:
    metrics.update(dict.fromkeys(retrieval_metrics(question, []), 0))
    if options.retrieval_only:
        return
    metrics.update(
        citation_validity=0,
        citation_precision=0 if question.answerable else None,
        abstention_accuracy=0,
        must_include=0 if question.must_include or question.must_include_any else None,
        must_not_include_violations=len(question.must_not_include),
        mode_accuracy=0 if question.expected_mode else None,
    )
    if not options.no_judge:
        metrics.update(faithfulness=0, correctness=0)


def _failures(scores: MetricValues) -> list[str]:
    checks = {
        "recall_at_5": "relevant pages missing at rank 5",
        "listing_recall": "expected records missing",
        "listing_precision": "unexpected records retrieved",
        "citation_validity": "missing or invalid citations",
        "citation_precision": "irrelevant citations",
        "abstention_accuracy": "incorrect abstention decision",
        "must_include": "required content missing",
        "mode_accuracy": "incorrect answer mode",
        "faithfulness": "judge found incomplete faithfulness",
        "correctness": "judge found incomplete correctness",
    }
    failures = [
        reason
        for key, reason in checks.items()
        if (value := scores.get(key)) is not None
        and value < (2 if key in {"faithfulness", "correctness"} else 1)
    ]
    if scores.get("must_not_include_violations"):
        failures.append("forbidden content included")
    return failures


async def _evaluate_question(
    question: GoldenQuestion,
    settings: Settings,
    options: RunOptions,
    route: Route,
    retrieve: Retrieve,
    answer: Answer | None,
    judge_provider: LLMProvider | None,
) -> dict[str, Any]:
    start = perf_counter()
    metrics: MetricValues = {}
    errors: list[str] = []
    row: dict[str, Any] = {
        "id": question.id,
        "category": question.category.value,
        "question": question.question,
        "answerable": question.answerable,
        "expected_mode": question.expected_mode,
        "relevant_page_ids": question.relevant_page_ids,
        "expected_records": question.expected_records,
        "metrics": metrics,
        "errors": errors,
    }
    try:
        decision, route_hit = await _route_question(question.question, route, settings, options)
        row.update(
            routed_mode=decision.mode, route_origin=decision.origin, route_cache_hit=route_hit
        )
    except Exception:  # noqa: BLE001 - evaluation artifacts omit provider and database errors.
        errors.append("Routing failed")
        _error_scores(question, options, metrics)
        metrics["total_latency_ms"] = _elapsed(start)
        return row
    finally:
        metrics["routing_latency_ms"] = _elapsed(start)

    retrieval_start = perf_counter()
    try:
        retrieval = await retrieve(question.question, decision, options.mode)
        row["retrieved"] = _retrieval_diagnostics(retrieval.chunks)
        if retrieval.status_counts is not None:
            row["status_counts"] = retrieval.status_counts
        metrics.update(retrieval_metrics(question, retrieval.chunks))
    except Exception:  # noqa: BLE001 - evaluation artifacts omit provider and database errors.
        errors.append("Retrieval failed")
        _error_scores(question, options, metrics)
        metrics["total_latency_ms"] = _elapsed(start)
        return row
    finally:
        metrics["retrieval_latency_ms"] = _elapsed(retrieval_start)
    if options.retrieval_only or answer is None:
        metrics["total_latency_ms"] = _elapsed(start)
        return row

    answer_start = perf_counter()
    cache_hit = False
    try:
        path = _response_cache_path(question.question, retrieval, settings, options)
        entry = read_cache(path, AnswerCacheEntry)
        cache_hit = entry is not None and entry.model_used in (None, settings.llm_model)
        row["response_cache_hit"] = cache_hit
        if not cache_hit or entry is None:
            entry = await answer(question.question, retrieval)
            if entry.model_used in (None, settings.llm_model):
                write_cache(path, entry)
        response = entry.response
        row["model_used"] = entry.model_used
        row["answer"] = response.model_dump(mode="json")
        chunks = {chunk.chunk_id: chunk for chunk in retrieval.chunks}
        if response.retrieved_chunk_ids:
            used_ids = set(response.retrieved_chunk_ids)
            chunks = {key: chunk for key, chunk in chunks.items() if key in used_ids}
        metrics.update(answer_metrics(question, response, chunks))
    except Exception:  # noqa: BLE001 - evaluation artifacts omit provider and database errors.
        errors.append("Answer generation or caching failed")
        _error_scores(question, options, metrics)
        return row
    finally:
        row["answer_elapsed_ms"] = _elapsed(answer_start)
        row["total_elapsed_ms"] = _elapsed(start)
        if not cache_hit:
            metrics["answer_latency_ms"] = row["answer_elapsed_ms"]
            metrics["total_latency_ms"] = row["total_elapsed_ms"]

    if not options.no_judge and judge_provider is not None:
        # The judge sees the same attributes (status, edit date, staleness) as the answer model.
        cited = {
            citation.label: render_evidence(
                Evidence(label=citation.label, chunk=chunks[citation.chunk_id]),
                stale_after_days=settings.stale_after_days,
            )
            for citation in response.citations
            if valid_citation(citation, chunks)
        }
        try:
            judgment, hit = await judge_answer(
                judge_provider,
                model=settings.llm_judge_model,
                question=question.question,
                notes=question.notes,
                answer=response.answer,
                evidence=cited,
                must_include=question.must_include,
                cache_dir=options.cache_dir / "judge" if options.cache_dir else None,
            )
            row["judge"] = judgment.model_dump(mode="json")
            row["judge_cache_hit"] = hit
            metrics.update(faithfulness=judgment.faithfulness, correctness=judgment.correctness)
        except Exception:  # noqa: BLE001 - evaluation artifacts omit provider and cache errors.
            errors.append("Judging or judge caching failed")
            metrics.update(faithfulness=0, correctness=0)
    return row


def _summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    metrics, counts = aggregate_with_counts(row["metrics"] for row in rows)
    return {
        **metrics,
        "questions": len(rows),
        "errored": sum(bool(row["errors"]) for row in rows),
        "n": counts,
        "route_origins": {
            origin: sum(row.get("route_origin") == origin for row in rows)
            for origin in ("llm", "fallback")
        },
    }


async def run_evaluation(
    golden: GoldenSet,
    settings: Settings,
    sessions: SessionFactory,
    options: RunOptions,
    *,
    route: Route,
    retrieve: Retrieve,
    answer: Answer | None = None,
    judge_provider: LLMProvider | None = None,
) -> dict[str, Any]:
    if not options.retrieval_only and (
        answer is None or (not options.no_judge and judge_provider is None)
    ):
        raise ValueError("Answer and enabled judge callables are required")
    questions = _select_questions(golden, options)
    config = _run_config(sessions, settings, golden, options)
    out = options.out or default_run_directory(options.mode)
    out.mkdir(mode=0o700, parents=True, exist_ok=options.out is not None)
    if any((out / name).exists() for name in ("results.json", "report.md")):
        raise FileExistsError("Evaluation artifacts already exist in the output directory")
    rows = [
        await _evaluate_question(
            question, settings, options, route, retrieve, answer, judge_provider
        )
        for question in questions
    ]
    grouped: dict[str, list[dict[str, Any]]] = {}
    failures = {}
    for row in rows:
        grouped.setdefault(row["category"], []).append(row)
        row["failures"] = [*row["errors"], *_failures(row["metrics"])]
        if row["failures"]:
            failures[row["id"]] = row["failures"]
    summary = _summarize(rows)
    per_category = {category: _summarize(group) for category, group in grouped.items()}
    results = {
        "config": config,
        "summary": summary,
        "per_category": per_category,
        "questions": rows,
        "failures": failures,
    }
    report = render_report(config, summary, per_category, failures)
    for name, contents in (
        ("results.json", json.dumps(results, ensure_ascii=False, indent=2, allow_nan=False) + "\n"),
        ("report.md", report),
    ):
        descriptor = os.open(out / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(contents)
    return results
