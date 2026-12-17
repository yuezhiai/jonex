"""规则冲突裁决：同一知识库里多份已发布规制出现同 id 规则时，人工选定来源。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Column, DateTime, String

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicRuleSelection(Base, TimestampMixin):
    __tablename__ = "logic_rule_selections"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    # 裁决属于某个 scope：同 rule_id 在不同 scope 里可以各自裁决，唯一键必须带 scope。
    # 存量多 scope 数据标 'legacy_unscoped'，等人工重裁。
    scope = Column(String(128), nullable=False, default="", server_default="", index=True)
    rule_id = Column(String(128), nullable=False)
    regulation_id = Column(String(64), nullable=False)
    # 裁决绑定的候选身份：来源或候选内容一变，这条裁决就失效（Phase 4 / D4）
    candidate_set_hash = Column(String(64), nullable=False, default='')
    selected_fingerprint = Column(String(64), nullable=False, default='')
    decided_by = Column(String(128), nullable=False, default='')
    decided_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope or "",
            "rule_id": self.rule_id,
            "regulation_id": self.regulation_id,
            "candidate_set_hash": self.candidate_set_hash or "",
            "selected_fingerprint": self.selected_fingerprint or "",
            "decided_by": self.decided_by or "",
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
        }


__all__ = ["LogicRuleSelection"]
