"""审查队列 ORM：批次与 durable job（迁移 012）。"""

from __future__ import annotations

from sqlalchemy import Column, DateTime, Integer, String, Text

from jonex_core.common.database import Base
from jonex_core.common.entity import TenantMixin, TimestampMixin


class LogicBatch(Base, TenantMixin, TimestampMixin):
    """目录 = 审查批次。"""

    __tablename__ = "logic_batches"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    # 审查运行单元固定为 (tenant, KB, scope)：同一 KB 下不同 scope 的规制互不合并
    scope = Column(String(128), nullable=True)
    folder_id = Column(String(64), nullable=False, default="")
    name = Column(String(255), nullable=False, default="")
    status = Column(String(32), nullable=False, default="idle")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope or "",
            "folder_id": self.folder_id,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class LogicReviewJob(Base, TenantMixin, TimestampMixin):
    """一次审查运行（durable job）。"""

    __tablename__ = "logic_review_jobs"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=True)  # 从 batch 继承，capture 时冻结进 snapshot
    batch_id = Column(String(64), nullable=False, index=True)
    status = Column(String(32), nullable=False, default="queued")
    # 最后进入过的执行阶段（与 status 同步推进）：capturing_inputs / materializing_evidence /
    # planning / running。重试按它续跑，所以它不是只读进度，而是「已经冻结到哪一步」的记录。
    stage = Column(String(32), nullable=False, default="", server_default="")
    lease_id = Column(String(64), nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=3)
    requested_generation = Column(Integer, nullable=False, default=1)
    processed_generation = Column(Integer, nullable=False, default=0)
    snapshot_id = Column(String(64), nullable=True)
    run_id = Column(String(64), nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope or "",
            "batch_id": self.batch_id,
            "status": self.status,
            "stage": self.stage or "",
            "lease_id": self.lease_id,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "requested_generation": self.requested_generation,
            "processed_generation": self.processed_generation,
            "snapshot_id": self.snapshot_id,
            "run_id": self.run_id,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "heartbeat_at": self.heartbeat_at.isoformat() if self.heartbeat_at else None,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
        }


__all__ = ["LogicBatch", "LogicReviewJob"]
