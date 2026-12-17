"""规制发布版本（不可变）：草稿可编辑，发布产物是一条 release。

见 docs/ontology/jonex-logic-rule-management-release-design.md D2。
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base


class LogicRegulationRelease(Base):
    __tablename__ = "logic_regulation_releases"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    regulation_id = Column(String(64), nullable=False, index=True)
    release_version = Column(Integer, nullable=False, default=1)
    ruleset_payload = Column(JSONB, nullable=False, default=dict)
    ruleset_hash = Column(String(64), nullable=False, default="")
    source_manifest = Column(JSONB, nullable=False, default=list)
    # 发布时把草稿的治理元数据一起冻结：release 不可变，元数据也随它不可变
    rule_metadata_json = Column(JSONB, nullable=False, default=dict)
    applicability_json = Column(
        JSONB, nullable=False, default=lambda: {"mode": "general", "document_category_codes": []},
    )
    rule_metadata_hash = Column(String(64), nullable=False, default="")
    regulation_applicability_hash = Column(String(64), nullable=False, default="")
    released_by = Column(String(128), nullable=False, default="")
    released_at = Column(DateTime, nullable=True)
    superseded_by = Column(String(64), nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "regulation_id": self.regulation_id,
            "release_version": int(self.release_version or 1),
            "ruleset_hash": self.ruleset_hash,
            "source_manifest": self.source_manifest or [],
            "released_by": self.released_by or "",
            "released_at": self.released_at.isoformat() if self.released_at else None,
            "superseded_by": self.superseded_by,
            "rule_count": len((self.ruleset_payload or {}).get("rules") or []),
            "rule_metadata_hash": self.rule_metadata_hash or "",
            "regulation_applicability_hash": self.regulation_applicability_hash or "",
            "rule_metadata": self.rule_metadata_json or {},
            "applicability": self.applicability_json or {},
        }


__all__ = ["LogicRegulationRelease"]
