"""Pure document ranking, record coverage, and answer metrics."""

from collections.abc import Iterable, Mapping, Sequence
from math import log2
from statistics import fmean

from app.domain.answers import AnswerResult, Citation
from app.domain.evidence import RetrievedChunk
from app.evaluation.schema import GoldenQuestion, document_key

MetricValues = dict[str, float | int | None]


def document_ranking(chunks: Sequence[RetrievedChunk]) -> list[str]:
    return list(dict.fromkeys(document_key(chunk.external_id) for chunk in chunks))


def retrieval_metrics(question: GoldenQuestion, chunks: Sequence[RetrievedChunk]) -> MetricValues:
    ranking = document_ranking(chunks)
    # Ranking metrics use relevant pages only. Listing questions are scored by record-set
    # recall/precision below: recall@5 over a 20-record set could never exceed 0.25.
    relevant = set(question.relevant_page_ids)
    values: MetricValues = {}
    if question.answerable and relevant:
        positions = [rank for rank, doc in enumerate(ranking, 1) if doc in relevant]
        dcg = sum(1 / log2(rank + 1) for rank in positions if rank <= 10)
        ideal = sum(1 / log2(rank + 1) for rank in range(1, min(10, len(relevant)) + 1))
        values.update(
            recall_at_5=sum(rank <= 5 for rank in positions) / len(relevant),
            recall_at_10=sum(rank <= 10 for rank in positions) / len(relevant),
            mrr=1 / positions[0] if positions else 0.0,
            ndcg_at_10=dcg / ideal,
        )
    if question.expected_records or (
        question.expected_mode == "listing" and "expected_records" in question.model_fields_set
    ):
        expected = set(question.expected_records)
        retrieved = set(ranking)
        hits = len(expected & retrieved)
        values.update(
            listing_recall=hits / len(expected) if expected else 1.0,
            listing_precision=hits / len(retrieved) if retrieved else float(not expected),
        )
    return values


def valid_citation(citation: Citation, chunks: Mapping[int, RetrievedChunk]) -> bool:
    chunk = chunks.get(citation.chunk_id)
    return (
        chunk is not None
        and citation.document_id == chunk.document_id
        and citation.url == chunk.source_url
    )


def answer_metrics(
    question: GoldenQuestion,
    answer: AnswerResult,
    chunks: Mapping[int, RetrievedChunk],
) -> MetricValues:
    relevant = set(question.relevant_page_ids) | set(question.expected_records)
    cited_docs = {citation.document_id for citation in answer.citations}
    relevant_docs = {
        chunk.document_id
        for chunk in chunks.values()
        if document_key(chunk.external_id) in relevant
    }
    normalized = answer.answer.casefold()
    values: MetricValues = {
        "citation_validity": int(
            all(valid_citation(citation, chunks) for citation in answer.citations)
            and (bool(answer.citations) or not answer.has_answer)
        ),
        "citation_precision": len(cited_docs & relevant_docs) / len(cited_docs)
        if cited_docs
        else None,
        "abstention_accuracy": int(answer.has_answer == question.answerable),
        "must_include": int(
            all(term.casefold() in normalized for term in question.must_include)
            and all(
                any(term.casefold() in normalized for term in group)
                for group in question.must_include_any
            )
        )
        if question.must_include or question.must_include_any
        else None,
        "must_not_include_violations": sum(
            term.casefold() in normalized for term in question.must_not_include
        ),
        "mode_accuracy": (
            int(answer.mode == question.expected_mode) if question.expected_mode else None
        ),
    }
    return values


def percentile(samples: Sequence[float], quantile: float) -> float:
    """Linearly interpolate between adjacent observations, including for two samples."""
    ordered = sorted(samples)
    low, fraction = divmod((len(ordered) - 1) * quantile, 1)
    left = int(low)
    right = min(left + 1, len(ordered) - 1)
    return ordered[left] + fraction * (ordered[right] - ordered[left])


def aggregate_with_counts(rows: Iterable[MetricValues]) -> tuple[MetricValues, dict[str, int]]:
    samples: dict[str, list[float]] = {}
    for row in rows:
        for name, value in row.items():
            if value is not None:
                samples.setdefault(name, []).append(value)
    result: MetricValues = {}
    counts: dict[str, int] = {}
    for name, values in samples.items():
        if name.endswith("_latency_ms"):
            for label, quantile in (("p50", 0.5), ("p95", 0.95)):
                key = f"{name.removesuffix('_ms')}_{label}_ms"
                result[key] = percentile(values, quantile)
                counts[key] = len(values)
            continue
        result[name] = int(sum(values)) if name == "must_not_include_violations" else fmean(values)
        counts[name] = len(values)
    return result, counts


def aggregate(rows: Iterable[MetricValues]) -> MetricValues:
    return aggregate_with_counts(rows)[0]
