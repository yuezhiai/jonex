"""解析结果版本（ResolvedRuleSetRelease，不可变）。

一条 row 冻结「某个 (tenant, KB, scope) 在某一刻可执行的规则集」：
内容、来源集合、解析口径三个 hash 组成身份，回滚永远新增 row。
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin

STATUS_PUBLISHED = "published"
STATUS_SUPERSEDED = "superseded"
STATUS_BLOCKED = "blocked"


class LogicResolvedRulesetRelease(Base, TimestampMixin):
    __tablename__ = "logic_resolved_ruleset_releases"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    status = Column(String(16), nullable=False, default=STATUS_PUBLISHED)
    ruleset_payload = Column(JSONB, nullable=False, default=dict)
    ruleset_hash = Column(String(64), nullable=False, default="")
    source_manifest = Column(JSONB, nullable=False, default=list)
    source_manifest_hash = Column(String(64), nullable=False, default="")
    resolution_manifest = Column(JSONB, nullable=False, default=dict)
    resolution_hash = Column(String(64), nullable=False, default="")
    governance_manifest = Column(JSONB, nullable=False, default=dict)
    rule_metadata_hash = Column(String(64), nullable=False, default="")
    rollback_of_id = Column(String(64), nullable=True)
    created_by = Column(String(128), nullable=False, default="")
    published_by = Column(String(128), nullable=False, default="")
    published_at = Column(DateTime, nullable=True)

    def identity(self) -> tuple[str, str, str]:
        return (self.ruleset_hash or "", self.source_manifest_hash or "", self.resolution_hash or "")

    def to_dict(self, *, with_payload: bool = False) -> dict:
        data = {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "status": self.status,
            "ruleset_hash": self.ruleset_hash,
            "source_manifest": self.source_manifest or [],
            "source_manifest_hash": self.source_manifest_hash,
            "resolution_hash": self.resolution_hash,
            "resolution_manifest": self.resolution_manifest or {},
            "governance_manifest": self.governance_manifest or {},
            "rule_metadata_hash": self.rule_metadata_hash,
            "rollback_of_id": self.rollback_of_id,
            "created_by": self.created_by,
            "published_by": self.published_by,
            "published_at": self.published_at.isoformat() if self.published_at else None,
            "rule_count": len((self.ruleset_payload or {}).get("rules") or []),
        }
        if with_payload:
            data["ruleset_payload"] = self.ruleset_payload or {}
        return data
