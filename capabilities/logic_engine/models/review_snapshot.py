"""审查快照与输入副本 ORM（迁移 013，append-only）。"""

from __future__ import annotations

from sqlalchemy import BigInteger, Column, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin


class LogicReviewSnapshot(Base, TimestampMixin):
    __tablename__ = "logic_review_snapshots"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False)
    # 一个 snapshot 只对应一个 scope（从 job 冻结），否则 DocumentRulePlan 的唯一键不成立
    scope = Column(String(128), nullable=True)
    batch_id = Column(String(64), nullable=False)
    job_id = Column(String(64), nullable=False, index=True)
    manifest_json = Column(JSONB, nullable=False, default=dict)
    manifest_sha256 = Column(String(64), nullable=False, default="")
    semantic_fingerprint = Column(String(64), nullable=False, default="")
    schema_fingerprint = Column(String(64), nullable=False, default="")
    axiom_fingerprint = Column(String(64), nullable=False, default="")
    rule_fingerprint = Column(String(64), nullable=False, default="")
    synonym_fingerprint = Column(String(64), nullable=False, default="")
    tool_binding_fingerprint = Column(String(64), nullable=False, default="")
    source_mapping_fingerprint = Column(String(64), nullable=False, default="")
    fact_catalog_hash = Column(String(64), nullable=False, default="")
    package_id = Column(String(64), nullable=True)
    package_version = Column(Integer, nullable=True)
    package_content_hash = Column(String(64), nullable=True)
    ruleset_id = Column(String(64), nullable=True)
    ruleset_hash = Column(String(64), nullable=True)
    review_profile_fingerprint = Column(String(64), nullable=False, default="")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "scope": self.scope or "",
            "batch_id": self.batch_id,
            "job_id": self.job_id,
            "manifest_sha256": self.manifest_sha256,
            "semantic_fingerprint": self.semantic_fingerprint,
            "fact_catalog_hash": self.fact_catalog_hash,
            "package": {
                "id": self.package_id,
                "package_version": self.package_version,
                "content_hash": self.package_content_hash,
            },
            "ruleset": {"id": self.ruleset_id, "hash": self.ruleset_hash},
            "review_profile_fingerprint": self.review_profile_fingerprint,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class LogicReviewInput(Base, TimestampMixin):
    __tablename__ = "logic_review_inputs"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    snapshot_id = Column(String(64), nullable=False, index=True)
    tenant_id = Column(String(64), nullable=False)
    knowledge_base_id = Column(String(128), nullable=False)
    document_id = Column(String(64), nullable=False)
    document_version_id = Column(String(64), nullable=True)
    version_no = Column(Integer, nullable=True)
    file_name = Column(String(512), nullable=False, default="")
    mime_type = Column(String(128), nullable=False, default="")
    size_bytes = Column(BigInteger, nullable=False, default=0)
    source_backend = Column(String(32), nullable=False, default="")
    source_key = Column(String(1024), nullable=False, default="")
    content_sha256 = Column(String(64), nullable=False, default="")
    input_backend = Column(String(32), nullable=False, default="")
    input_key = Column(String(1024), nullable=False, default="")
    input_object_version = Column(String(128), nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "snapshot_id": self.snapshot_id,
            "document_id": self.document_id,
            "file_name": self.file_name,
            "mime_type": self.mime_type,
            "size_bytes": self.size_bytes,
            "content_sha256": self.content_sha256,
            "input_backend": self.input_backend,
            "input_key": self.input_key,
        }


__all__ = ["LogicReviewInput", "LogicReviewSnapshot"]
