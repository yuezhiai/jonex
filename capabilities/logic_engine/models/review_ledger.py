"""审查账本 ORM：观测 / 求值 / 运行汇总（迁移 014，前两者 append-only）。"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Double, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicFactObservation(Base):
    __tablename__ = "logic_fact_observations"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    snapshot_id = Column(String(64), nullable=False, index=True)
    run_id = Column(String(64), nullable=False)
    document_input_id = Column(String(64), nullable=False)
    fact_path = Column(String(512), nullable=False)
    # 同一 (snapshot, input, path) 内的观测序号：按 reader 产出顺序从 0 递增，写入后不变
    observation_ordinal = Column(Integer, nullable=False, default=0, server_default="0")
    raw_value = Column(Text, nullable=True)
    normalized_value = Column(Text, nullable=True)
    value_type = Column(String(32), nullable=False, default="string")
    reader_profile_hash = Column(String(64), nullable=False, default="")
    confidence = Column(Double, nullable=False, default=0.0)
    eligibility = Column(String(32), nullable=False, default="qualified")
    eligibility_reason = Column(Text, nullable=True)
    evidence_json = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime, nullable=True)


class LogicRuleEvaluation(Base):
    __tablename__ = "logic_rule_evaluations"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    run_id = Column(String(64), nullable=False, index=True)
    snapshot_id = Column(String(64), nullable=False)
    document_input_id = Column(String(64), nullable=False)
    rule_id = Column(String(128), nullable=False)
    rule_content_hash = Column(String(64), nullable=False, default="")
    ruleset_hash = Column(String(64), nullable=False, default="")
    evaluator_version = Column(String(32), nullable=False, default="ruleset-ir-v1")
    status = Column(String(32), nullable=False, default="")
    action = Column(String(32), nullable=False, default="")
    reason = Column(Text, nullable=True)
    observation_ids = Column(JSONB, nullable=False, default=list)
    created_at = Column(DateTime, nullable=True)


class LogicReviewRun(Base, TimestampMixin):
    __tablename__ = "logic_review_runs"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False)
    batch_id = Column(String(64), nullable=False, index=True)
    job_id = Column(String(64), nullable=False)
    snapshot_id = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="succeeded")
    overall = Column(String(32), nullable=False, default="")
    summary_json = Column(JSONB, nullable=False, default=dict)
    # 回放：用快照重算出的 run 记 kind=replay，并指回原始 run
    kind = Column(String(16), nullable=False, default='review')
    replay_of = Column(String(64), nullable=True)
    replay_match = Column(Boolean, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "batch_id": self.batch_id,
            "job_id": self.job_id,
            "snapshot_id": self.snapshot_id,
            "status": self.status,
            "overall": self.overall,
            "summary": self.summary_json or {},
            "kind": self.kind or "review",
        }


__all__ = ["LogicFactObservation", "LogicReviewRun", "LogicRuleEvaluation"]
