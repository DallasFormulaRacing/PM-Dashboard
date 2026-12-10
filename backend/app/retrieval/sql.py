"""Shared authorization, filtering, and evidence projection for SQL retrieval."""

from collections.abc import Callable, Mapping
from datetime import date

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import TextClause

from app.domain.evidence import RetrievedChunk, RetrieverName
from app.retrieval.base import RetrievalFilters

SessionFactory = Callable[[], Session]
FilterParams = dict[str, str | list[str] | date]

AUTHORIZED_DOCUMENTS = """
    FROM rag.documents d
    JOIN rag.source_registry r ON r.id = d.approved_via_source_id
"""
CHUNK_JOIN = "JOIN rag.chunks c ON c.document_id = d.id"
CHUNK_COLUMNS = """
    c.id AS chunk_id, d.id AS document_id, d.external_id, d.title, d.source,
    d.source_url, c.content, c.heading_path, c.page_number, c.section_reference,
    d.document_kind, d.record_status, d.record_state, d.last_modified, d.data_source_id
"""
_QUESTION_CONTROLS = dict.fromkeys(set(range(32)) - {ord("\n"), ord("\t")})


class RetrievalError(RuntimeError):
    """Stored evidence could not be retrieved. Contains no query or document data."""


def clean_search_question(question: str) -> str:
    return question.translate(_QUESTION_CONTROLS)


def _like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def document_filters(
    filters: RetrievalFilters | None,
) -> tuple[str, FilterParams]:
    """Return static SQL clauses with separately bound filter values."""

    clauses = [
        "d.status = 'active'", "d.visibility = 'shared'", "r.is_enabled", "r.visibility = 'shared'",
    ]
    params: FilterParams = {}
    if filters is None:
        return " AND ".join(clauses), params

    if ids := [value for value in filters.data_source_ids if value.strip()]:
        clauses.append("d.data_source_id = ANY(:data_source_ids)")
        params["data_source_ids"] = ids
    if filters.record_states:
        clauses.append("d.record_state = ANY(:record_states)")
        params["record_states"] = list(filters.record_states)
    if kinds := [value for value in filters.document_kinds if value.strip()]:
        clauses.append("d.document_kind = ANY(:document_kinds)")
        params["document_kinds"] = kinds

    # Routed terms name parts of one Notion path (for example "Software" and "Cloud"), so every
    # term must match the data source name or an ancestor; OR would widen to the whole area.
    terms = [_like_pattern(term.strip()) for term in filters.project_terms if term.strip()]
    for index, term in enumerate(dict.fromkeys(terms)):
        name = f"project_term_{index}"
        clauses.append(f"""
            (d.metadata->>'data_source_name' ILIKE :{name}
             OR EXISTS (
                SELECT 1 FROM unnest(d.ancestor_path) AS ancestor(name)
                WHERE ancestor.name ILIKE :{name}
             ))
        """)
        params[name] = term
    if filters.assignee and (assignee := filters.assignee.strip()):
        clauses.append("""
            EXISTS (
                SELECT 1 FROM unnest(d.assignee_names) AS assignee(name)
                WHERE assignee.name ILIKE :assignee
            )
        """)
        params["assignee"] = f"%{_like_pattern(assignee)}%"
    if filters.due_after is not None:
        clauses.append("d.due_date >= :due_after")
        params["due_after"] = filters.due_after
    if filters.due_before is not None:
        clauses.append("d.due_date <= :due_before")
        params["due_before"] = filters.due_before
    return " AND ".join(clauses), params


def has_filters(filters: RetrievalFilters | None) -> bool:
    return bool(document_filters(filters)[1])


def fetch_chunks(
    session_factory: SessionFactory,
    statement: TextClause,
    params: Mapping[str, object],
    name: RetrieverName,
) -> list[RetrievedChunk]:
    try:
        with session_factory() as session:
            rows = session.execute(statement, params).mappings()
            return [
                RetrievedChunk(**row, ranks={name: rank})
                for rank, row in enumerate(rows, start=1)
            ]
    except (SQLAlchemyError, ValidationError):
        raise RetrievalError("Could not retrieve stored evidence") from None
