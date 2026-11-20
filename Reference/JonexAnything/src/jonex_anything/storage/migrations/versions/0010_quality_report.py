"""ingest_tasks：加解析质量报告列（`quality_report` JSONB）

解析质量门禁（2026-10-14，观测档：只提示、不拦截）。可空 JSONB：

- `NULL` = **没跑**（旧行 / 质检段失败 / 该路径不产报告）—— 与「跑过且产出了报告」
  必须可区分，故**不给 server_default**：默认值会把「没跑」静默改写成别的档
  （同 0005 `modality_enrich` 的理由）。
- 报告全文落这一列。⚠️ MinerU 的 md **全文不落这里**（百页 PDF 可达 MB 级）：
  md 走对象存储，报告里只留对象键 + 摘要（spec §5.3）。

Revision ID: 0010_quality_report
Revises: 0009_artifact_kind_local_path
Create Date: 2026-10-14

⚠ 2026-10-17 改号：原 `0008_quality_report` 与 origin/dev 的
`0008_raw_artifact_delivery` 同以 `0007_delivery_versioning` 为父，形成两个
alembic head。合并时把本迁移接到 `0009_artifact_kind_local_path` 之后。
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_quality_report"
down_revision = "0009_artifact_kind_local_path"
branch_labels = None
depends_on = None

_COLUMN = "quality_report"


def upgrade() -> None:
    op.add_column(
        "ingest_tasks",
        sa.Column(_COLUMN, postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    # 列随本迁移新增，回退就是删掉它（0008 之前的 schema 里没有这一列）。
    # ⚠ **有损**（同 0006 / 0007 的注明）：已入库的报告随列一起消失，且**不可重建**
    # —— 报告描述的是「当时那份解析产物」，重跑质检只能得到今天的产物（源侧输入
    # 早已不在了）。返工时报告为 NULL 的存量行要靠重新入库才补得回来。
    op.drop_column("ingest_tasks", _COLUMN)
