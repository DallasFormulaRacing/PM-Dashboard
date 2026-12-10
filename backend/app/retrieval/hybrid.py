"""Fuse ranked dense and keyword results with reciprocal rank fusion."""

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence

from app.config import Settings
from app.domain.evidence import RetrievedChunk, RetrieverName
from app.retrieval.base import RetrievalFilters, Retriever, RouteDecision
from app.retrieval.sql import has_filters


def reciprocal_rank_fusion(
    lists: Mapping[RetrieverName, Sequence[RetrievedChunk]], k: int,
) -> list[RetrievedChunk]:
    """Assign each chunk one contribution per retriever using its first rank."""

    chunks: dict[int, RetrievedChunk] = {}
    ranks: defaultdict[int, dict[RetrieverName, int]] = defaultdict(dict)
    for name, hits in lists.items():
        for rank, hit in enumerate(hits, start=1):
            chunks.setdefault(hit.chunk_id, hit)
            ranks[hit.chunk_id].setdefault(name, rank)

    fused = [
        chunk.model_copy(update={
            "score": sum(1 / (k + rank) for rank in sorted(ranks[chunk_id].values())),
            "ranks": ranks[chunk_id],
        })
        for chunk_id, chunk in chunks.items()
    ]
    return sorted(fused, key=lambda chunk: (-chunk.score, chunk.chunk_id))


class HybridRetriever:
    def __init__(
        self, dense: Retriever, keyword: Retriever, rrf_k: int, per_doc_cap: int, top_k: int,
        *, candidates: int = 30,
    ) -> None:
        self._dense = dense
        self._keyword = keyword
        self._rrf_k = rrf_k
        self._per_doc_cap = per_doc_cap
        self._top_k = top_k
        self._candidates = candidates

    async def retrieve(
        self, question: str, *, filters: RetrievalFilters | None = None, limit: int | None = None,
    ) -> list[RetrievedChunk]:
        top_k = self._top_k if limit is None else min(limit, self._top_k)
        if top_k <= 0 or self._per_doc_cap <= 0:
            return []
        dense, keyword = await asyncio.gather(
            self._dense.retrieve(question, filters=filters, limit=self._candidates),
            self._keyword.retrieve(question, filters=filters, limit=self._candidates),
        )
        results: list[RetrievedChunk] = []
        counts: Counter[int] = Counter()
        for chunk in reciprocal_rank_fusion({"dense": dense, "keyword": keyword}, self._rrf_k):
            if counts[chunk.document_id] >= self._per_doc_cap:
                continue
            results.append(chunk)
            counts[chunk.document_id] += 1
            if len(results) == top_k:
                break
        return results


async def retrieve_for_question(
    question: str, decision: RouteDecision, settings: Settings, *,
    dense: Retriever, hybrid: Retriever, listing: Retriever,
) -> list[RetrievedChunk]:
    """Dispatch to the configured retriever and merge listing evidence first."""

    filters = decision.filters
    # Routed project names are ambiguous ("IC" is a team, a chip and a competition), so only
    # listing searches use them as hard filters. Lookup and draft searches cover the whole
    # authorized corpus, keeping only an explicit data-source scope.
    search_filters = (
        filters if decision.mode == "listing"
        else RetrievalFilters(data_source_ids=filters.data_source_ids)
    )

    dense_only = settings.retrieval_mode == "dense"
    search = dense if dense_only else hybrid
    limit = settings.retrieval_top_k
    if dense_only:
        limit = min(limit, settings.retrieval_candidates)
    # A record state alone ("what's pending?") would list the 40 earliest open records across
    # the whole corpus and crowd out the search hits, so listing needs a project, assignee,
    # date or data-source scope.
    scoped = has_filters(filters.model_copy(update={"record_states": []}))
    if (
        settings.retrieval_mode == "hybrid_listing"
        and decision.mode in ("listing", "draft")
        and scoped
    ):
        records, hits = await asyncio.gather(
            listing.retrieve(question, filters=filters, limit=settings.listing_max_records),
            search.retrieve(question, filters=search_filters, limit=limit),
        )
        merged: dict[int, RetrievedChunk] = {}
        for chunk in (*records, *hits):
            merged.setdefault(chunk.chunk_id, chunk)
        hits = list(merged.values())
    else:
        hits = await search.retrieve(question, filters=search_filters, limit=limit)

    if not hits and decision.mode == "listing" and len(filters.project_terms) > 1:
        # Terms are ANDed; "Alpha and Beta" names two projects, so retry each term on its own.
        per_term = await asyncio.gather(*(
            retrieve_for_question(
                question,
                decision.model_copy(update={
                    "filters": filters.model_copy(update={"project_terms": [term]}),
                }),
                settings, dense=dense, hybrid=hybrid, listing=listing,
            )
            for term in filters.project_terms
        ))
        merged = {chunk.chunk_id: chunk for chunks in per_term for chunk in chunks}
        return list(merged.values())
    if not hits and has_filters(search_filters) and decision.mode in ("lookup", "draft"):
        return await search.retrieve(question, limit=limit)
    return hits
