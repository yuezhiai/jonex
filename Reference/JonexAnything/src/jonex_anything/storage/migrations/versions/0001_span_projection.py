"""span projection: parsed_spans / parsed_chunks / parsed_chunk_spans

Revision ID: 0001_span_projection
Revises:
Create Date: 2026-09-21
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_span_projection"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "parsed_spans",
        sa.Column("span_id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("kb_id", sa.String(length=64), nullable=False),
        sa.Column("doc_id", sa.String(length=64), nullable=False),
        sa.Column("content_index", sa.Integer(), nullable=False),
        sa.Column("span_type", sa.String(length=32), nullable=False),
        sa.Column("page_idx", sa.Integer(), nullable=True),
        sa.Column(
            "bbox",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "origin", sa.String(length=16), server_default="top-left", nullable=False
        ),
        sa.Column("time_start", sa.Numeric(precision=10, scale=3), nullable=True),
        sa.Column("time_end", sa.Numeric(precision=10, scale=3), nullable=True),
        sa.Column("text", sa.Text(), nullable=True),
        sa.Column("reading_order", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("span_id", name="parsed_spans_pkey"),
        sa.UniqueConstraint(
            "tenant_id", "kb_id", "doc_id", "reading_order", name="uq_spans_doc_order"
        ),
        sa.UniqueConstraint(
            "tenant_id", "kb_id", "doc_id", "span_id", name="uq_spans_identity"
        ),
    )
    op.create_index(
        "ix_spans_doc_order",
        "parsed_spans",
        ["tenant_id", "kb_id", "doc_id", "reading_order"],
    )

    op.create_table(
        "parsed_chunks",
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("kb_id", sa.String(length=64), nullable=False),
        sa.Column("doc_id", sa.String(length=64), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("reference_id", sa.String(length=16), nullable=True),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("file_source", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            postgresql.TIMESTAMP(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "kb_id", "doc_id", "chunk_index", name="parsed_chunks_pkey"
        ),
    )

    op.create_table(
        "parsed_chunk_spans",
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("kb_id", sa.String(length=64), nullable=False),
        sa.Column("doc_id", sa.String(length=64), nullable=False),
        sa.Column("chunk_index", sa.Integer(), nullable=False),
        sa.Column("span_id", sa.BigInteger(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("text_start", sa.Integer(), nullable=True),
        sa.Column("text_end", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint(
            "tenant_id",
            "kb_id",
            "doc_id",
            "chunk_index",
            "span_id",
            name="parsed_chunk_spans_pkey",
        ),
        sa.UniqueConstraint(
            "tenant_id",
            "kb_id",
            "doc_id",
            "chunk_index",
            "ordinal",
            name="uq_cs_ordinal",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "kb_id", "doc_id", "chunk_index"],
            ["parsed_chunks.tenant_id", "parsed_chunks.kb_id", "parsed_chunks.doc_id", "parsed_chunks.chunk_index"],
            name="fk_cs_chunk",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "kb_id", "doc_id", "span_id"],
            ["parsed_spans.tenant_id", "parsed_spans.kb_id", "parsed_spans.doc_id", "parsed_spans.span_id"],
            name="fk_cs_span",
            ondelete="CASCADE",
        ),
    )
    op.create_index("ix_cs_span", "parsed_chunk_spans", ["span_id"])


def downgrade() -> None:
    op.drop_index("ix_cs_span", table_name="parsed_chunk_spans")
    op.drop_table("parsed_chunk_spans")
    op.drop_table("parsed_chunks")
    op.drop_index("ix_spans_doc_order", table_name="parsed_spans")
    op.drop_table("parsed_spans")
