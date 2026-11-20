"""交付面加列：ingest_tasks.deliver_raw_artifact

P3b（2026-10-17）：jonex_wiki 库的 parse 切 jxa 后，引擎需把 MinerU content_list
落到共享卷。可空布尔 = 「调用方没给」，None 与 False 行为相同（不交付），
但保留 NULL 以便按列统计「有多少任务没表过态」。

Revision ID: 0008_raw_artifact_delivery
Revises: 0007_delivery_versioning
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_raw_artifact_delivery"
down_revision = "0007_delivery_versioning"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ingest_tasks", sa.Column("deliver_raw_artifact", sa.Boolean(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ingest_tasks", "deliver_raw_artifact")
