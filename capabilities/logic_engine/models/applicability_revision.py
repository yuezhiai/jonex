"""适用范围版本（ApplicabilityRevision，不可变）。

一条 row 冻结「这版可执行规则对哪些文档分类适用」。历史 plan 按主键读它，
所以 superseded 行不删除；回滚永远新增行（`rollback_of_id` 指向历史版本）。
"""

from __future__ import annotations

from sqlalchemy import Column, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin

STATUS_ACTIVE = "active"
STATUS_SUPERSEDED = "superseded"


class LogicApplicabilityRevision(Base, TimestampMixin):
    __tablename__ = "logic_applicability_revisions"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    resolved_ruleset_release_id = Column(String(64), nullable=False, default="")
    resolved_ruleset_hash = Column(String(64), nullable=False, default="")
    source_governance_manifest = Column(JSONB, nullable=False, default=list)
    applicability_snapshot = Column(JSONB, nullable=False, default=dict)
    applicability_revision_hash = Column(String(64), nullable=False, default="")
    status = Column(String(16), nullable=False, default=STATUS_ACTIVE)
    superseded_by = Column(String(64), nullable=True)
    rollback_of_id = Column(String(64), nullable=True)

    def to_dict(self, *, with_snapshot: bool = False) -> dict:
        data = {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "resolved_ruleset_release_id": self.resolved_ruleset_release_id,
            "resolved_ruleset_hash": self.resolved_ruleset_hash,
            "applicability_revision_hash": self.applicability_revision_hash,
            "status": self.status,
            "superseded_by": self.superseded_by,
            "rollback_of_id": self.rollback_of_id,
            "source_count": len(self.source_governance_manifest or []),
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if with_snapshot:
            data["applicability_snapshot"] = self.applicability_snapshot or {}
        return data
