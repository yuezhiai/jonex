"""交付面加列：ingest_tasks.deliver_artifact_kind / local_path

P4b（2026-10-17）：openkb 库的 parse 切 jxa 后，引擎要按 per-task 的产物类型
（`content_list` / `content_md`）交付；local 对象存储的文档则由 KB 传共享卷上的
绝对路径，引擎直接复制读取（不经预签名 URL）。

两列都可空：`NULL` = 调用方没给（与空串 / `content_list` 默认值可区分）。
⚠ 不许加 server_default —— 会把「没给过」改成「明确给了某个值」。

Revision ID: 0009_artifact_kind_local_path
Revises: 0008_raw_artifact_delivery
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_artifact_kind_local_path"
down_revision = "0008_raw_artifact_delivery"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "ingest_tasks",
        sa.Column("deliver_artifact_kind", sa.String(length=16), nullable=True),
    )
    op.add_column(
        "ingest_tasks", sa.Column("local_path", sa.Text(), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ingest_tasks", "local_path")
    op.drop_column("ingest_tasks", "deliver_artifact_kind")
