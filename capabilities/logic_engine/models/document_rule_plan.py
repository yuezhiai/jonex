"""文档规则计划（DocumentRulePlan，R7）。

一条 row = 某次审查快照里，某份文档对每条规则的计划状态：
`executed` / `not_applicable` / `blocked_by_missing_classification`。
报告与文件详情以 `entries_json` 为权威，旧的 `applicable_rule_ids` 不再作数。
"""

from __future__ import annotations

from sqlalchemy import Column, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin

PLAN_READY = "ready"
PLAN_ATTENTION = "attention_required"
PLAN_NO_APPLICABLE = "no_applicable_rules"

STATUS_EXECUTED = "executed"
STATUS_NOT_APPLICABLE = "not_applicable"
STATUS_BLOCKED = "blocked_by_missing_classification"


class LogicDocumentRulePlan(Base, TimestampMixin):
    __tablename__ = "logic_document_rule_plans"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    snapshot_id = Column(String(64), nullable=False, index=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    document_id = Column(String(128), nullable=False)
    document_version_no = Column(Integer, nullable=False, default=0, server_default="0")
    resolved_ruleset_release_id = Column(String(64), nullable=False, default="")
    resolved_ruleset_hash = Column(String(64), nullable=False, default="")
    applicability_revision_id = Column(String(64), nullable=False, default="")
    applicability_revision_hash = Column(String(64), nullable=False, default="")
    applicability_snapshot = Column(JSONB, nullable=False, default=dict)
    classification_snapshot = Column(JSONB, nullable=False, default=dict)
    entries_json = Column(JSONB, nullable=False, default=list)
    plan_hash = Column(String(64), nullable=False, default="")
    plan_status = Column(String(32), nullable=False, default=PLAN_READY)

    def to_dict(self, *, with_entries: bool = False) -> dict:
        data = {
            "id": self.id,
            "snapshot_id": self.snapshot_id,
            "scope": self.scope,
            "document_id": self.document_id,
            "document_version_no": int(self.document_version_no or 0),
            "resolved_ruleset_release_id": self.resolved_ruleset_release_id,
            "resolved_ruleset_hash": self.resolved_ruleset_hash,
            "applicability_revision_id": self.applicability_revision_id,
            "applicability_revision_hash": self.applicability_revision_hash,
            "plan_hash": self.plan_hash,
            "plan_status": self.plan_status,
            "entry_count": len(self.entries_json or []),
            # 文件页要显示"最近一次计划是什么时候冻的"
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
        if with_entries:
            data["entries"] = list(self.entries_json or [])
            data["applicability_snapshot"] = self.applicability_snapshot or {}
            data["classification_snapshot"] = self.classification_snapshot or {}
        return data
