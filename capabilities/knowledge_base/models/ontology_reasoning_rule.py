#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""推理规则 ORM。

对应表：`knowledge_base.ontology_reasoning_rules`（T2，2026-11-17）。

规则是 KB 级业务实体：AST 为权威，`text` 只作展示；`status` 是唯一启停开关，
`content_revision` / `content_hash` 只随内容变化，切换状态不制造内容修订冲突。
"""
import uuid

from sqlalchemy import Column, Integer, String, Text, text as sa_text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import (
    AuditMixin,
    SoftDeleteMixin,
    TenantMixin,
    TimestampMixin,
)

RULE_STATUS_ACTIVE = "active"
RULE_STATUS_INACTIVE = "inactive"
RULE_STATUSES = (RULE_STATUS_ACTIVE, RULE_STATUS_INACTIVE)

RULE_MODE_STRUCTURED = "structured"
RULE_MODE_DSL = "dsl"
RULE_MODES = (RULE_MODE_STRUCTURED, RULE_MODE_DSL)

RULE_ORIGIN_STUDIO = "studio"
RULE_ORIGIN_PLATFORM = "platform"
RULE_ORIGIN_IMPORTED = "imported"
RULE_ORIGINS = (RULE_ORIGIN_STUDIO, RULE_ORIGIN_PLATFORM, RULE_ORIGIN_IMPORTED)


def _ast_atom_to_structured(atom) -> dict:
    if not isinstance(atom, dict):
        return {}
    if atom.get("kind") == "rel":
        return {
            "kind": "relation",
            "subject": f"?{atom.get('s') or ''}",
            "relation": atom.get("p") or "",
            "object": f"?{atom.get('o') or ''}",
        }
    if atom.get("kind") == "type":
        return {
            "kind": "type",
            "subject": f"?{atom.get('s') or ''}",
            "type": atom.get("cls") or "",
        }
    return {}


def _derive_structured_rule(premises, conclusion) -> dict:
    return {
        "premises": [
            item for item in (_ast_atom_to_structured(a) for a in (premises or [])) if item
        ],
        "conclusion": _ast_atom_to_structured(conclusion or {}),
    }


class OntologyReasoningRule(
    TenantMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base,
):
    """一条 Horn 规则（KB 级）。"""

    __tablename__ = "ontology_reasoning_rules"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    #: 业务键：Studio 发布沿用其规则 id；平台新建生成 r_<uuid>。
    rule_key = Column(String(64), nullable=False, default=lambda: f"r_{uuid.uuid4().hex}")
    name = Column(String(128), nullable=False)
    #: 作者编写的规则文本（展示用）；AST 为权威。
    text = Column(Text, nullable=False)
    premises = Column(
        JSONB, nullable=False, default=list, server_default=sa_text("'[]'::jsonb"),
    )
    conclusion = Column(
        JSONB, nullable=False, default=dict, server_default=sa_text("'{}'::jsonb"),
    )
    status = Column(
        String(16), nullable=False, default=RULE_STATUS_ACTIVE,
        server_default=sa_text("'active'"),
    )
    #: 规则编辑形态：structured（结构化表单）/ dsl（DSL 文本）。
    rule_mode = Column(
        String(16), nullable=False, default=RULE_MODE_DSL,
        server_default=sa_text("'dsl'"),
    )
    #: 结构化配置（{premises, conclusion}）；历史 / 导入行可为空，读时由 AST 派生。
    structured_rule = Column(JSONB, nullable=True)
    origin = Column(
        String(16), nullable=False, default=RULE_ORIGIN_IMPORTED,
        server_default=sa_text("'imported'"),
    )
    module = Column(String(64), nullable=True)
    #: 内容版本：name / premises / conclusion / description 变化时 +1（不含 status）。
    content_revision = Column(
        Integer, nullable=False, default=1, server_default=sa_text("1"),
    )
    content_hash = Column(String(64), nullable=True)
    description = Column(Text, nullable=True)

    def to_dict(self) -> dict:
        # 响应只暴露两态 status；历史三态（proposed/rejected）统一按关闭处理。
        status = RULE_STATUS_ACTIVE if self.status == RULE_STATUS_ACTIVE else RULE_STATUS_INACTIVE
        text = self.text or ""
        return {
            "id": self.id,
            "tenant_id": self.tenant_id,
            "knowledge_base_id": self.knowledge_base_id,
            "rule_key": self.rule_key,
            "name": self.name,
            "text": text,
            "dsl": text,
            "premises": self.premises or [],
            "conclusion": self.conclusion or {},
            "rule_mode": self.rule_mode or RULE_MODE_DSL,
            "structured_rule": _derive_structured_rule(
                self.premises, self.conclusion,
            ) if not (
                isinstance(self.structured_rule, dict)
                and self.structured_rule.get("premises")
                and self.structured_rule.get("conclusion")
            ) else self.structured_rule,
            "status": status,
            "origin": self.origin,
            "module": self.module,
            "content_revision": self.content_revision or 0,
            "content_hash": self.content_hash,
            "description": self.description,
            "created_by": self.created_by,
            "updated_by": self.updated_by,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = [
    "OntologyReasoningRule",
    "RULE_MODES",
    "RULE_MODE_DSL",
    "RULE_MODE_STRUCTURED",
    "RULE_ORIGINS",
    "RULE_ORIGIN_IMPORTED",
    "RULE_ORIGIN_PLATFORM",
    "RULE_ORIGIN_STUDIO",
    "RULE_STATUSES",
    "RULE_STATUS_ACTIVE",
    "RULE_STATUS_INACTIVE",
]
