"""ingest_tasks：入库任务表（P3a）

Revision ID: 0003_ingest_tasks
Revises: 0002_span_content_snapshot
Create Date: 2026-09-23
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003_ingest_tasks"
down_revision = "0002_span_content_snapshot"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "ingest_tasks",
        sa.Column("task_id", postgresql.UUID(as_uuid=False), primary_key=True),
        sa.Column("idempotency_key", sa.String(128), nullable=True),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("kb_id", sa.String(64), nullable=False),
        sa.Column("doc_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="PENDING"),
        sa.Column("file_url", sa.Text(), nullable=False),
        sa.Column("file_name", sa.String(255), nullable=True),
        sa.Column("preset", sa.String(64), nullable=True),
        sa.Column("error_code", sa.String(32), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("span_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("chunk_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("pushed_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("skipped_empty_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("lightrag_doc_ids", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.Column("updated_at", sa.TIMESTAMP(timezone=True), nullable=False,
                  server_default=sa.func.now()),
        sa.UniqueConstraint("idempotency_key", name="uq_ingest_tasks_idempotency_key"),
    )
    op.create_index("ix_ingest_tasks_scope", "ingest_tasks",
                    ["tenant_id", "kb_id", "doc_id"])
    op.create_index("ix_ingest_tasks_status", "ingest_tasks", ["status"])


def downgrade() -> None:
    op.drop_index("ix_ingest_tasks_status", table_name="ingest_tasks")
    op.drop_index("ix_ingest_tasks_scope", table_name="ingest_tasks")
    op.drop_table("ingest_tasks")
