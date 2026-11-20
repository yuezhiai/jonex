"""ingest_tasks：删除推送计数与 LightRAG 文档 ID 三列

产物边界收缩到切片（2026-09-24），推送移出引擎，三列随之删除。

Revision ID: 0004_drop_push_columns
Revises: 0003_ingest_tasks
Create Date: 2026-09-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004_drop_push_columns"
down_revision = "0003_ingest_tasks"
branch_labels = None
depends_on = None

_COLUMNS = ("pushed_count", "skipped_empty_count", "lightrag_doc_ids")


def upgrade() -> None:
    for name in _COLUMNS:
        op.drop_column("ingest_tasks", name)


def downgrade() -> None:
    # 逐字按 0003_ingest_tasks.py:36-39 的原始定义加回，保证可回退
    op.add_column(
        "ingest_tasks",
        sa.Column("pushed_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "ingest_tasks",
        sa.Column("skipped_empty_count", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "ingest_tasks",
        sa.Column("lightrag_doc_ids", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
    )
