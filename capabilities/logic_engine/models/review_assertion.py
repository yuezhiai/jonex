"""回归断言集模型。

断言自带样本文本与期望结论；改规则后重跑即可知道哪条口径变了。
"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicReviewAssertion(Base, TimestampMixin):
    __tablename__ = "logic_review_assertions"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False)
    scope = Column(String(128), nullable=False, default="")
    name = Column(String(256), nullable=False, default="")
    sample_text = Column(Text, nullable=False, default="")
    expected_json = Column(JSONB, nullable=False, default=dict)
    # 最近一次复算：{passed, diffs[], actualOverall, ranAt}
    last_run_json = Column(JSONB, nullable=False, default=dict)
    last_run_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope,
            "name": self.name,
            "sample_text": self.sample_text,
            "expected": self.expected_json or {},
            "last_run": self.last_run_json or {},
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


__all__ = ["LogicReviewAssertion"]
