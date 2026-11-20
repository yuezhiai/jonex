"""parsed_spans：加 MinerU 标题层级真值

甲阶段（2026-09-26）。可空列，`None` = 该 span 没有标题层级
（**合法状态，不是数据错误** —— spec I3）。

不给 server_default：存量行落 `NULL` 正是我们要的 —— 旧文档没有这个字段，
补齐只能靠重新入库；`NULL` 会让它们走 D6 的回落分支（正则），行为与今天一致。

Revision ID: 0006_span_text_level
Revises: 0005_modality_enrich
Create Date: 2026-09-26
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_span_text_level"
down_revision = "0005_modality_enrich"
branch_labels = None
depends_on = None

_COLUMN = "text_level"


def upgrade() -> None:
    op.add_column("parsed_spans", sa.Column(_COLUMN, sa.Integer(), nullable=True))


def downgrade() -> None:
    # 列随本迁移新增，回退就是删掉它（0006 之前的 schema 里没有这一列）。
    #
    # ⚠ **这一步是有损的**：`drop_column` 之后重新 upgrade，得到的是全 `NULL` 的一列。
    # 甲阶段的既定回滚路径就是 `alembic downgrade`（不是 env 开关），若回滚发生在
    # 「已按新代码入库了一批文档」之后，那批文档的层级真值就**永久丢失**、静默回落
    # 正则，补齐只能重新入库。删列必然有损、不是设计缺陷 —— 写在这里是为了让做
    # 回滚决策的人知道自己放弃了什么。
    op.drop_column("parsed_spans", _COLUMN)
