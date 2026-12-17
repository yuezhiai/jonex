"""人工改判事件模型（append-only）。

触发器挡住 UPDATE/DELETE：改判只能「再追加一条」，历史永远读得出来。
"""

from __future__ import annotations

from sqlalchemy import Column, String, Text

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicFactDecision(Base, TimestampMixin):
    __tablename__ = "logic_fact_decisions"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, default="")
    run_id = Column(String(64), nullable=False)
    target_type = Column(String(16), nullable=False, default="rule")
    target_key = Column(String(256), nullable=False, default="")
    decision = Column(String(32), nullable=False, default="")
    reason = Column(Text, nullable=False, default="")
    decided_by = Column(String(128), nullable=False, default="")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "knowledge_base_id": self.knowledge_base_id,
            "target_type": self.target_type,
            "target_key": self.target_key,
            "decision": self.decision,
            "reason": self.reason,
            "decided_by": self.decided_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


__all__ = ["LogicFactDecision"]
