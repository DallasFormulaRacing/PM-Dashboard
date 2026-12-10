"""Add indexing metadata, embedding reuse keys, and answer diagnostics.

Revision ID: 0002
Revises: 0001
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DOCUMENT_TEXT_COLUMNS = (
    "document_kind", "record_status", "record_state", "data_source_id",
    "chunking_version", "embedding_model",
)


def upgrade() -> None:
    for name in _DOCUMENT_TEXT_COLUMNS:
        op.add_column("documents", sa.Column(name, sa.Text()), schema="rag")
    for name in ("ancestor_path", "assignee_names"):
        op.add_column(
            "documents",
            sa.Column(name, sa.ARRAY(sa.Text()), nullable=False, server_default=sa.text("'{}'")),
            schema="rag",
        )
    op.add_column("documents", sa.Column("due_date", sa.Date()), schema="rag")
    documents = sa.table(
        "documents",
        sa.column("metadata", postgresql.JSONB()),
        sa.column("data_source_id", sa.Text()),
        schema="rag",
    )
    op.execute(
        documents.update()
        .where(sa.func.jsonb_typeof(documents.c.metadata["data_source_id"]) == "string")
        .values(data_source_id=documents.c.metadata["data_source_id"].astext)
    )
    op.create_check_constraint(
        op.f("ck_documents_record_state_valid"),
        "documents",
        "record_state IN ('open', 'completed')",
        schema="rag",
    )
    for name in ("data_source_id", "record_state"):
        op.create_index(f"ix_documents_{name}", "documents", [name], schema="rag")
    op.create_index(
        "ix_documents_metadata", "documents", ["metadata"], schema="rag", postgresql_using="gin"
    )

    # Legacy vectors lack the full embedding input. An empty key prevents their reuse.
    op.add_column(
        "chunks",
        sa.Column("embedding_input_hash", sa.Text(), nullable=False, server_default=""),
        schema="rag",
    )
    op.alter_column("chunks", "embedding_input_hash", server_default=None, schema="rag")
    op.create_index(
        "ix_chunks_embedding_input_hash", "chunks", ["embedding_input_hash"], schema="rag"
    )
    op.add_column(
        "chunks",
        sa.Column("references", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'")),
        schema="rag",
    )

    op.add_column("sync_runs", sa.Column("source_registry_id", sa.BigInteger()), schema="rag")
    op.create_foreign_key(
        op.f("fk_sync_runs_source_registry_id_source_registry"),
        "sync_runs", "source_registry", ["source_registry_id"], ["id"],
        source_schema="rag", referent_schema="rag", ondelete="SET NULL",
    )
    op.create_table(
        "answer_logs",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("question_sha256", sa.Text(), nullable=False),
        sa.Column("mode", sa.Text(), nullable=False),
        sa.Column(
            "retrieved_chunk_ids", sa.ARRAY(sa.BigInteger()),
            nullable=False, server_default=sa.text("'{}'"),
        ),
        sa.Column(
            "cited_chunk_ids", sa.ARRAY(sa.BigInteger()),
            nullable=False, server_default=sa.text("'{}'"),
        ),
        sa.Column("has_answer", sa.Boolean(), nullable=False),
        sa.Column("latency_ms", sa.Integer(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("error", sa.Text()),
        schema="rag",
    )


def downgrade() -> None:
    op.drop_table("answer_logs", schema="rag")
    op.drop_column("sync_runs", "source_registry_id", schema="rag")
    op.drop_index("ix_chunks_embedding_input_hash", table_name="chunks", schema="rag")
    op.drop_column("chunks", "references", schema="rag")
    op.drop_column("chunks", "embedding_input_hash", schema="rag")
    for name in ("metadata", "record_state", "data_source_id"):
        op.drop_index(f"ix_documents_{name}", table_name="documents", schema="rag")
    op.drop_constraint(
        op.f("ck_documents_record_state_valid"), "documents", type_="check", schema="rag"
    )
    for name in (*_DOCUMENT_TEXT_COLUMNS, "due_date", "assignee_names", "ancestor_path"):
        op.drop_column("documents", name, schema="rag")
