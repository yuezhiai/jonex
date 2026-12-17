"""规则引擎自己的知识库与文件表（R11：独立部署用）。

与平台表的关系：

- `knowledge_base.knowledge_info` 放**所有**引擎的知识库，列表页读它；
- `logic_engine.knowledge_info` 只放规则引擎的库，由平台写入时用触发器**同事务**镜像
  （见 migrations/025），所以这里**没有写入入口**，只读；
- `logic_engine.knowledge_documents` 才是规则引擎的文件表：上传由网关按 kb_type 分发，
  解析产物写在 `parsed_text`，capture 直接读它。
"""

from __future__ import annotations

from sqlalchemy import BigInteger, Boolean, Column, DateTime, Integer, SmallInteger, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TenantMixin, TimestampMixin

STATUS_UPLOADED = "uploaded"
STATUS_PARSING = "parsing"
STATUS_PARSED = "parsed"
STATUS_PARSE_FAILED = "parse_failed"


class LogicKnowledgeInfo(Base, TenantMixin, TimestampMixin):
    """规则引擎知识库登记（只读镜像，写入口在平台侧触发器）。"""

    __tablename__ = "knowledge_info"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    space_id = Column(String(64), nullable=False, default="")
    name = Column(String(255), nullable=False, default="")
    description = Column(Text, nullable=False, default="")
    kb_type = Column(String(32), nullable=False, default="jonex_logic")
    status = Column(String(32), nullable=False, default="")
    owner_id = Column(String(64), nullable=False, default="")
    document_count = Column(Integer, nullable=False, default=0)
    is_deleted = Column(SmallInteger, nullable=False, default=0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "space_id": self.space_id,
            "name": self.name,
            "description": self.description or "",
            "kb_type": self.kb_type,
            "status": self.status or "",
            "owner_id": self.owner_id or "",
            "document_count": int(self.document_count or 0),
            "is_deleted": int(self.is_deleted or 0),
        }


class LogicKnowledgeDocument(Base, TenantMixin, TimestampMixin):
    """规则引擎的文件表：一行 = 一份材料。"""

    __tablename__ = "knowledge_documents"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    folder_id = Column(String(64), nullable=False, default="")
    file_name = Column(String(512), nullable=False, default="")
    file_size = Column(BigInteger, nullable=False, default=0)
    mime_type = Column(String(128), nullable=False, default="")
    storage_backend = Column(String(32), nullable=False, default="local")
    storage_key = Column(String(1024), nullable=False, default="")
    content_hash = Column(String(64), nullable=False, default="")
    status = Column(String(32), nullable=False, default=STATUS_UPLOADED)
    parse_task_id = Column(String(128), nullable=False, default="")
    parse_error = Column(Text, nullable=False, default="")
    parsed_text = Column(Text, nullable=False, default="")
    parsed_at = Column(DateTime, nullable=True)
    extra_metadata = Column(JSONB, nullable=False, default=dict)
    is_deleted = Column(SmallInteger, nullable=False, default=0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "folder_id": self.folder_id or "",
            "file_name": self.file_name,
            "file_size": int(self.file_size or 0),
            "mime_type": self.mime_type,
            "storage_backend": self.storage_backend,
            "storage_key": self.storage_key,
            "content_hash": self.content_hash or "",
            "status": self.status,
            "parse_task_id": self.parse_task_id or "",
            "parse_error": self.parse_error or "",
            "parsed_at": self.parsed_at.isoformat() if self.parsed_at else None,
            "extra_metadata": self.extra_metadata or {},
            "is_deleted": int(self.is_deleted or 0),
        }


__all__ = [
    "LogicKnowledgeDocument",
    "LogicKnowledgeInfo",
    "STATUS_PARSE_FAILED",
    "STATUS_PARSED",
    "STATUS_PARSING",
    "STATUS_UPLOADED",
]


class LogicKbTool(Base, TenantMixin, TimestampMixin):
    """规则引擎侧的知识库工具镜像（写入口在 knowledge_base.kb_tools 的触发器）。"""

    __tablename__ = "kb_tools"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    tool_name = Column(String(128), nullable=False)
    name = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    input_schema = Column(JSONB, nullable=False, default=dict)
    output_schema = Column(JSONB, nullable=False, default=dict)
    runtime = Column(JSONB, nullable=True)
    secret_encrypted = Column(Text, nullable=True)
    enabled = Column(Boolean, nullable=False, default=True)
    read_only = Column(Boolean, nullable=False, default=False)
    kind = Column(String(16), nullable=False, default="http")
    capability_json = Column(JSONB, nullable=False, default=dict)
    config_shape_hash = Column(String(64), nullable=False, default="")
    last_test_at = Column(DateTime, nullable=True)
    last_test_status = Column(String(32), nullable=False, default="")
    last_test_error_code = Column(String(64), nullable=False, default="")
    last_test_duration_ms = Column(Integer, nullable=True)
    last_test_config_shape_hash = Column(String(64), nullable=False, default="")
    created_by = Column(String(64), nullable=True)
    updated_by = Column(String(64), nullable=True)
    is_deleted = Column(SmallInteger, nullable=False, default=0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "tool_name": self.tool_name,
            "name": self.name,
            "description": self.description or "",
            "input_schema": self.input_schema or {},
            "output_schema": self.output_schema or {},
            "runtime": self.runtime,
            "enabled": bool(self.enabled),
            "read_only": bool(self.read_only),
            "kind": self.kind or "http",
            "capability_json": self.capability_json or {},
            "config_shape_hash": self.config_shape_hash or "",
            "last_test_at": self.last_test_at.isoformat() if self.last_test_at else None,
            "last_test_status": self.last_test_status or "",
            "last_test_error_code": self.last_test_error_code or "",
            "last_test_duration_ms": self.last_test_duration_ms,
            "last_test_config_shape_hash": self.last_test_config_shape_hash or "",
            "is_deleted": int(self.is_deleted or 0),
        }
