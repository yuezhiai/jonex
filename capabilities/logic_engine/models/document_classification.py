"""文档分类字典与文档当前分类（R6）。

- `LogicDocumentCategory`：KB + scope 内的分类字典。
- `LogicDocumentClassification`：每个 (`document_id`, `version_no`) 在每个 scope 的分类状态。

`status=suggested` 只表示候选已生成，**不等于分类已确认**；确认必须走确认动作
（空间管理 AND `logic:classification:confirm`）。
"""

from __future__ import annotations

from sqlalchemy import Boolean, Column, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import TimestampMixin

STATUS_CONFIRMED = "confirmed"
STATUS_SUGGESTED = "suggested"
STATUS_MISSING = "missing"

SOURCE_MANUAL = "manual"
SOURCE_CLASSIFIER = "classifier"
SOURCE_IMPORT = "import"
SOURCE_INHERITED = "inherited"


class LogicDocumentCategory(Base, TimestampMixin):
    __tablename__ = "logic_document_categories"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    code = Column(String(64), nullable=False)
    name = Column(String(128), nullable=False, default="")
    description = Column(String(512), nullable=False, default="")
    enabled = Column(Boolean, nullable=False, default=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope": self.scope,
            "code": self.code,
            "name": self.name,
            "description": self.description,
            "enabled": bool(self.enabled),
        }


class LogicDocumentClassification(Base, TimestampMixin):
    __tablename__ = "logic_document_classifications"
    __table_args__ = {"schema": "logic_engine"}

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    scope = Column(String(128), nullable=False, default="")
    document_id = Column(String(128), nullable=False)
    # NULL 与 0 是同一版：列上 NOT NULL，写入侧统一归一
    document_version_no = Column(Integer, nullable=False, default=0, server_default="0")
    category_codes = Column(JSONB, nullable=False, default=list)
    status = Column(String(16), nullable=False, default=STATUS_MISSING)
    source = Column(String(16), nullable=False, default=SOURCE_MANUAL)
    suggestions_json = Column(JSONB, nullable=False, default=list)
    classifier_version = Column(String(64), nullable=True)
    inherited_from_version_no = Column(Integer, nullable=True)
    # 内容指纹：同内容的重试可直接复用已确认分类
    content_sha256 = Column(String(64), nullable=False, default="", server_default="")
    # 文档删除后置位：分类行保留（历史 plan 仍按 id 读），但不再作为当前分类
    invalidated_at = Column(DateTime(timezone=True), nullable=True)
    confirmed_by = Column(String(128), nullable=True)
    # timestamptz：复用确认时间时会从已读行原样带回，naive/aware 混用会炸
    confirmed_at = Column(DateTime(timezone=True), nullable=True)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "scope": self.scope,
            "document_id": self.document_id,
            "document_version_no": int(self.document_version_no or 0),
            "category_codes": list(self.category_codes or []),
            "status": self.status,
            "source": self.source,
            "suggestions": list(self.suggestions_json or []),
            "classifier_version": self.classifier_version,
            "inherited_from_version_no": self.inherited_from_version_no,
            "content_sha256": self.content_sha256 or "",
            "invalidated_at": self.invalidated_at.isoformat() if self.invalidated_at else None,
            "confirmed_by": self.confirmed_by,
            "confirmed_at": self.confirmed_at.isoformat() if self.confirmed_at else None,
        }
