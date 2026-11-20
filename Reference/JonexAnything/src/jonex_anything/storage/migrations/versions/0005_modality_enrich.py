"""ingest_tasks：加模态富化的 per-task 开关

P3b（2026-09-24）。可空列，`None` = 跟随 env 总闸
`JONEX_ANYTHING_MODALITY_ENRICH`（spec §5.12）。

Revision ID: 0005_modality_enrich
Revises: 0004_drop_push_columns
Create Date: 2026-09-24
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_modality_enrich"
down_revision = "0004_drop_push_columns"
branch_labels = None
depends_on = None

_COLUMN = "modality_enrich"


def upgrade() -> None:
    # **不给 server_default**：加一列 `NOT NULL DEFAULT false` 能把存量行一次填平，
    # 但那正是这里必须避免的 —— 「没给过」（NULL，跟随全局）与「明确不要富化」
    # （false）是两件事，默认值会把前者整体改写成后者（静默反向）。
    op.add_column(
        "ingest_tasks",
        sa.Column(_COLUMN, sa.Boolean(), nullable=True),
    )


def downgrade() -> None:
    # 列随本迁移新增，回退就是删掉它（0005 之前的 schema 里没有这一列）。
    op.drop_column("ingest_tasks", _COLUMN)
