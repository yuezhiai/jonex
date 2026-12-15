# -*- coding: utf-8 -*-
"""阶段一：结构化数据资产的运行、转换版本与 semantic 发布记录。

**只做 Knowledge Base 侧运行扩展**：
- 资产标识复用 `data_governance` 的 `asset_type / asset_id`，本模块不建资产主表；
- 质量、血缘、标准仍归 `data_governance`，不在这里双写；
- semantic 物理表在平台 PostgreSQL 的独立 schema（`kb_sem_*`），由发布服务
  原子切换；本表只记录 active 指针与版本。
"""
from __future__ import annotations

from uuid import uuid4

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import SoftDeleteMixin, TenantMixin, TimestampMixin

RUN_STATUSES = (
    "draft", "pending_dispatch", "building", "validating", "publishing",
    "succeeded", "failed",
    # 自动发布跳过（复杂/降级表）：需要人工在转换预览里处理后发布。
    "pending_review",
)
PUBLICATION_STATUSES = ("active", "rolled_back", "failed")
MANAGED_BATCH_STATUSES = (
    "pending_dispatch", "extracting", "validating", "publishing",
    "succeeded", "failed", "cancelled", "reused",
)


class KbDataIngestionRun(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "kb_data_ingestion_runs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid4().hex)
    space_id = Column(String(64), nullable=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    document_id = Column(String(64), nullable=False, index=True)
    asset_type = Column(String(32), nullable=False, default="file_table")
    asset_id = Column(String(256), nullable=False, index=True)
    source_hash = Column(String(64), nullable=False)
    table_sig = Column(String(64), nullable=False, default="")
    table_index = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="draft")
    stage = Column(String(32), nullable=True)
    error_message = Column(Text, nullable=True)
    profile_json = Column(JSONB, nullable=False, default=dict)
    manifest_json = Column(JSONB, nullable=False, default=dict)
    build_spec_hash = Column(String(64), nullable=True)
    # Task Center 发布任务与租约。`execution_id` 是本次派发的 fencing 身份：
    # 切 active 前必须与当前值一致，过期 worker 不得覆盖新发布。
    task_center_task_id = Column(String(64), nullable=True, index=True)
    execution_id = Column(String(64), nullable=True)
    lease_owner = Column(String(128), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    fencing_token = Column(BigInteger, nullable=False, default=0)
    cancel_requested = Column(Boolean, nullable=False, default=False)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id or "",
            "knowledge_base_id": self.knowledge_base_id,
            "document_id": self.document_id,
            "asset_type": self.asset_type,
            "asset_id": self.asset_id,
            "source_hash": self.source_hash,
            "table_sig": self.table_sig or "",
            "table_index": int(self.table_index or 0),
            "status": self.status,
            "stage": self.stage or "",
            "error_message": self.error_message or "",
            "profile": self.profile_json or {},
            "manifest": self.manifest_json or {},
            "build_spec_hash": self.build_spec_hash or "",
            "task_center_task_id": self.task_center_task_id or "",
            "execution_id": self.execution_id or "",
            "lease_owner": self.lease_owner or "",
            "lease_expires_at": (
                self.lease_expires_at.isoformat()
                if self.lease_expires_at else ""
            ),
            "fencing_token": int(self.fencing_token or 0),
            "cancel_requested": bool(self.cancel_requested),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class KbDataTransformationVersion(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "kb_data_transformation_versions"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    asset_id = Column(String(256), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    spec_json = Column(JSONB, nullable=False, default=dict)
    build_spec_hash = Column(String(64), nullable=False)
    status = Column(String(32), nullable=False, default="draft")

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "asset_id": self.asset_id,
            "version": int(self.version or 0),
            "spec": self.spec_json or {},
            "build_spec_hash": self.build_spec_hash,
            "status": self.status,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }


class KbSemanticPublication(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    __tablename__ = "kb_semantic_publications"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid4().hex)
    space_id = Column(String(64), nullable=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    asset_type = Column(String(32), nullable=False, default="file_table")
    asset_id = Column(String(256), nullable=False, index=True)
    ingestion_run_id = Column(String(64), nullable=True)
    transformation_version_id = Column(String(64), nullable=True)
    semantic_schema = Column(String(128), nullable=False)
    table_name = Column(String(128), nullable=False)
    active_version = Column(Integer, nullable=False, default=1)
    source_hash = Column(String(64), nullable=False)
    build_spec_hash = Column(String(64), nullable=False)
    row_count = Column(BigInteger, nullable=False, default=0)
    column_count = Column(Integer, nullable=False, default=0)
    status = Column(String(32), nullable=False, default="active")
    published_at = Column(DateTime, nullable=True)
    # 阶段二 B：受管入湖来源。文件表格发布保持 source_kind=file_table、
    # 其余字段为空；外部数据库受管发布填 data_source_id / 来源表 / 批次。
    data_source_id = Column(String(64), nullable=True, index=True)
    source_kind = Column(String(32), nullable=False, default="file_table")
    source_batch_id = Column(String(64), nullable=True)
    source_schema = Column(String(128), nullable=True)
    source_table = Column(String(128), nullable=True)
    source_observed_at = Column(DateTime(timezone=True), nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id or "",
            "knowledge_base_id": self.knowledge_base_id,
            "asset_type": self.asset_type,
            "asset_id": self.asset_id,
            "ingestion_run_id": self.ingestion_run_id or "",
            "transformation_version_id": self.transformation_version_id or "",
            "semantic_schema": self.semantic_schema,
            "table_name": self.table_name,
            "active_version": int(self.active_version or 0),
            "source_hash": self.source_hash,
            "build_spec_hash": self.build_spec_hash,
            "row_count": int(self.row_count or 0),
            "column_count": int(self.column_count or 0),
            "status": self.status,
            "published_at": (
                self.published_at.isoformat() if self.published_at else ""
            ),
            "data_source_id": self.data_source_id or "",
            "source_kind": self.source_kind or "file_table",
            "source_batch_id": self.source_batch_id or "",
            "source_schema": self.source_schema or "",
            "source_table": self.source_table or "",
            "source_observed_at": (
                self.source_observed_at.isoformat()
                if self.source_observed_at else ""
            ),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class KbManagedIngestionBatch(TenantMixin, TimestampMixin, SoftDeleteMixin, Base):
    """阶段二 B：外部数据库受管入湖批次。

    一行只对应**一张源表**的一次全量抽取。同一 `source_snapshot_hash` 重复
    刷新复用 active，不追加行；批次历史只留元数据与 raw manifest。
    """

    __tablename__ = "kb_managed_ingestion_batches"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid4().hex)
    space_id = Column(String(64), nullable=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    data_source_id = Column(String(64), nullable=False, index=True)
    asset_id = Column(String(256), nullable=False, index=True)
    source_schema = Column(String(128), nullable=False)
    source_table = Column(String(128), nullable=False)
    status = Column(String(32), nullable=False, default="pending_dispatch")
    stage = Column(String(32), nullable=True)
    mode = Column(String(16), nullable=False, default="full")
    source_catalog_hash = Column(String(64), nullable=True)
    extract_sql_hash = Column(String(64), nullable=True)
    source_snapshot_hash = Column(String(64), nullable=True)
    build_spec_hash = Column(String(64), nullable=True)
    row_count = Column(BigInteger, nullable=False, default=0)
    column_count = Column(Integer, nullable=False, default=0)
    source_observed_at = Column(DateTime(timezone=True), nullable=True)
    task_center_task_id = Column(String(64), nullable=True, index=True)
    execution_id = Column(String(64), nullable=True)
    lease_owner = Column(String(128), nullable=True)
    lease_expires_at = Column(DateTime, nullable=True)
    fencing_token = Column(BigInteger, nullable=False, default=0)
    cancel_requested = Column(Boolean, nullable=False, default=False)
    spec_json = Column(JSONB, nullable=False, default=dict)
    raw_manifest_json = Column(JSONB, nullable=False, default=dict)
    error_message = Column(Text, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id or "",
            "knowledge_base_id": self.knowledge_base_id,
            "data_source_id": self.data_source_id,
            "asset_id": self.asset_id,
            "source_schema": self.source_schema,
            "source_table": self.source_table,
            "status": self.status,
            "stage": self.stage or "",
            "mode": self.mode,
            "source_catalog_hash": self.source_catalog_hash or "",
            "extract_sql_hash": self.extract_sql_hash or "",
            "source_snapshot_hash": self.source_snapshot_hash or "",
            "build_spec_hash": self.build_spec_hash or "",
            "row_count": int(self.row_count or 0),
            "column_count": int(self.column_count or 0),
            "source_observed_at": (
                self.source_observed_at.isoformat()
                if self.source_observed_at else ""
            ),
            "task_center_task_id": self.task_center_task_id or "",
            "execution_id": self.execution_id or "",
            "lease_owner": self.lease_owner or "",
            "lease_expires_at": (
                self.lease_expires_at.isoformat()
                if self.lease_expires_at else ""
            ),
            "fencing_token": int(self.fencing_token or 0),
            "cancel_requested": bool(self.cancel_requested),
            "spec": self.spec_json or {},
            "raw_manifest": self.raw_manifest_json or {},
            "error_message": self.error_message or "",
            "started_at": self.started_at.isoformat() if self.started_at else "",
            "finished_at": self.finished_at.isoformat() if self.finished_at else "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = [
    "KbDataIngestionRun",
    "KbDataTransformationVersion",
    "KbManagedIngestionBatch",
    "KbSemanticPublication",
    "MANAGED_BATCH_STATUSES",
    "PUBLICATION_STATUSES",
    "RUN_STATUSES",
]
