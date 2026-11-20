"""交付面加列：ingest_tasks.content_generation + parsed_chunks.updated_at

rev2（2026-10-01）。两列均 additive：
- `content_generation` 可空 = 「调用方没给」（仅溯源，不承担版本判定）；
- `parsed_chunks.updated_at` NOT NULL + server_default now()：存量行回填为迁移时刻，
  此后全替换建新行走默认值、富化 UPDATE 由 `update_chunk_contents` 显式补写。

Revision ID: 0007_delivery_versioning
Revises: 0006_span_text_level
Create Date: 2026-10-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_delivery_versioning"
down_revision = "0006_span_text_level"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ingest_tasks", sa.Column("content_generation", sa.Integer(), nullable=True)
    )
    op.add_column(
        "parsed_chunks",
        sa.Column(
            "updated_at",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    # 两列随本迁移新增，回退就是删掉它们。
    # ⚠ **有损**（同 0006 的注明）：重新 upgrade 后 `updated_at` 全回填为迁移时刻、
    # 富化历史丢失；`content_generation` 全 NULL。删列必然有损，不是设计缺陷。
    op.drop_column("parsed_chunks", "updated_at")
    op.drop_column("ingest_tasks", "content_generation")
