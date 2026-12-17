"""`reasoner.jobs` ORM。

DDL 见 `deploy/postgres/migrations/022_reasoner.sql`。
作业只记录**引用与结论**，制品本身在 MinIO。
"""
from sqlalchemy import BigInteger, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = {"schema": "reasoner"}

    id = Column(String(64), primary_key=True)
    kind = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False, default="queued")
    priority = Column(Integer, nullable=False, default=100)

    #: 幂等键（同 key 的 queued/running/succeeded 作业直接复用）。
    cache_key = Column(String(512), nullable=True)
    tbox_hash = Column(String(128), nullable=True)
    artifact_sha256 = Column(String(64), nullable=True)
    artifact_object_key = Column(String(1024), nullable=True)

    engine = Column(String(32), nullable=False, default="fake")
    engine_version = Column(String(64), nullable=True)
    guard_version = Column(String(32), nullable=True)
    contract_version = Column(String(32), nullable=False, default="1.0")
    profile = Column(String(16), nullable=True)

    request = Column(JSONB, nullable=False, default=dict)
    result = Column(JSONB, nullable=True)
    error_code = Column(String(64), nullable=True)
    error_message = Column(Text, nullable=True)

    attempts = Column(Integer, nullable=False, default=0)
    max_attempts = Column(Integer, nullable=False, default=2)

    created_at = Column(DateTime, nullable=False)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)


class Artifact(Base):
    """制品索引行：对象本体在 MinIO，这里只记录写入过的键。

    DDL 见 `deploy/postgres/migrations/025_reasoner_artifacts.sql`。
    """

    __tablename__ = "artifacts"
    __table_args__ = {"schema": "reasoner"}

    object_key = Column(String(1024), primary_key=True)
    kind = Column(String(32), nullable=False)

    tbox_hash = Column(String(128), nullable=True)
    artifact_sha256 = Column(String(64), nullable=True)
    size_bytes = Column(BigInteger, nullable=True)
    job_id = Column(String(64), nullable=True)

    meta = Column(JSONB, nullable=False, default=dict)

    created_at = Column(DateTime, nullable=False)
    last_written_at = Column(DateTime, nullable=False)


__all__ = ["Artifact", "Job"]
