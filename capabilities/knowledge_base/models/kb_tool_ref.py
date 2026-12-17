"""Knowledge Base — KB 引用平台/租户工具（unified tool registry · 设计 §4.4）。

对应表：knowledge_base.kb_tool_refs（终态 DDL：migrations/003_knowledge_base.sql）
只表达「这个 KB 允许用这个 business_domain 工具」+ 参数覆盖；不含凭据（v2.9 决定）。
"""
from __future__ import annotations

from sqlalchemy import Boolean, Column, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import SoftDeleteMixin, TenantMixin, TimestampMixin

TOOL_PROVIDER_BUSINESS_DOMAIN = "business_domain"


class KbToolRef(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    """一行 = 一个 KB 对某个 business_domain 工具的显式引用。"""

    __tablename__ = "kb_tool_refs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    tool_provider = Column(String(32), nullable=False, default=TOOL_PROVIDER_BUSINESS_DOMAIN)
    tool_id = Column(String(64), nullable=False)
    params_override = Column(JSONB, nullable=False, default=dict)
    enabled = Column(Boolean, nullable=False, default=True)
    created_by = Column(String(64), nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "tool_provider": self.tool_provider,
            "tool_id": self.tool_id,
            "params_override": self.params_override or {},
            "enabled": bool(self.enabled),
            "created_by": self.created_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = ["KbToolRef", "TOOL_PROVIDER_BUSINESS_DOMAIN"]
