#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""虚拟语义发布 — 外部 PostgreSQL 的只读语义契约。

与 `KbSemanticPublication`（文件表格物化为平台 semantic 表）不同，本模型
**不复制数据**：它只登记某个外部数据源里允许模型访问的 schema / 表 / 列 /
Join，以及只读角色和执行限额。NL→SQL 仍实时查询外部库，候选召回与 SQL
allowlist 都以这份契约为准。
"""
from __future__ import annotations

import uuid

from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import SoftDeleteMixin, TenantMixin, TimestampMixin

PUBLICATION_STATUSES = ("active", "archived")

#: 默认执行限额。数值与产品确认口径一致，落库后可按发布覆盖。
DEFAULT_LIMITS: dict[str, int] = {
    "statement_timeout_ms": 5000,
    "max_rows": 200,
    "max_concurrency": 2,
    "max_tables": 5,
    "max_joins": 3,
}

#: 限额允许范围（服务层校验，避免把超时/并发写成 0 或天文数字）。
LIMIT_RANGES: dict[str, tuple[int, int]] = {
    "statement_timeout_ms": (100, 30000),
    "max_rows": (1, 1000),
    "max_concurrency": (1, 10),
    "max_tables": (1, 20),
    "max_joins": (0, 20),
}


class KbVirtualSemanticPublication(
    TenantMixin, TimestampMixin, SoftDeleteMixin, Base,
):
    """外部数据库的虚拟语义发布（每 KB + 数据源最多一个 active）。"""

    __tablename__ = "kb_virtual_semantic_publications"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    space_id = Column(String(64), nullable=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    data_source_id = Column(String(64), nullable=False, index=True)
    engine = Column(String(32), nullable=False, default="postgres")
    # 显式语义 schema：不允许空值，也不允许读路径回退 public。
    schema_name = Column(String(128), nullable=False)
    #: 允许访问的表，存 `schema.table` 全名（裸名按后缀匹配）。
    table_allowlist = Column(JSONB, nullable=False, default=list)
    #: 表 → 允许列 → {display_name, unit, precision, dimension, description}
    column_contract = Column(JSONB, nullable=False, default=dict)
    #: 允许的 Join：[{left_table,left_column,right_table,right_column}]
    join_allowlist = Column(JSONB, nullable=False, default=list)
    reader_role = Column(String(128), nullable=False)
    limits = Column(JSONB, nullable=False, default=dict)
    #: 减负元数据：`{"exclusions": {tables, columns}, "catalog": 发布快照}`。
    #: exclusions 让「人只维护例外」跨发布保留；catalog 是上一版实际发布契约
    #: 的表/列/类型快照，供下一次发布只审 diff。查询侧不读这个字段。
    contract_meta = Column(JSONB, nullable=False, default=dict)
    status = Column(String(32), nullable=False, default="active")
    version = Column(Integer, nullable=False, default=1)
    source_catalog_hash = Column(String(64), nullable=True)
    published_by = Column(String(128), nullable=True)
    published_at = Column(DateTime(timezone=True), nullable=True)
    last_tested_at = Column(DateTime(timezone=True), nullable=True)
    # 发布/校验失败时保留可读原因；active 发布通常为空。
    reason_code = Column(String(64), nullable=True)
    reason = Column(Text, nullable=True)

    def effective_limits(self) -> dict[str, int]:
        return {**DEFAULT_LIMITS, **(self.limits or {})}

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id or "",
            "knowledge_base_id": self.knowledge_base_id,
            "data_source_id": self.data_source_id,
            "engine": self.engine,
            "schema_name": self.schema_name,
            "table_allowlist": list(self.table_allowlist or []),
            "column_contract": dict(self.column_contract or {}),
            "join_allowlist": list(self.join_allowlist or []),
            "reader_role": self.reader_role,
            "limits": self.effective_limits(),
            "contract_meta": dict(self.contract_meta or {}),
            "status": self.status,
            "version": int(self.version or 1),
            "source_catalog_hash": self.source_catalog_hash,
            "published_by": self.published_by,
            "published_at": (
                self.published_at.isoformat() if self.published_at else None
            ),
            "last_tested_at": (
                self.last_tested_at.isoformat() if self.last_tested_at else None
            ),
            "reason_code": self.reason_code,
            "reason": self.reason,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = [
    "DEFAULT_LIMITS",
    "LIMIT_RANGES",
    "PUBLICATION_STATUSES",
    "KbVirtualSemanticPublication",
]
