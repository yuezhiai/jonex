#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体定义层 ORM（对象 / 属性 / 关系 / 约束）。

四张表是 KB 级文档本体定义的唯一权威；编译结果（ontology_compiled_schemas）
由定义表投影得到。父类（parent_codes）与父属性（parent_attributes）是对象 /
属性自身的普通列，独立存储，不与 ontology_axioms 同步。
"""
import uuid

from sqlalchemy import Boolean, Column, Integer, String, Text, text as sa_text
from sqlalchemy.dialects.postgresql import JSONB

from jonex_core.common.database import Base
from jonex_core.common.entity import (
    AuditMixin,
    SoftDeleteMixin,
    TenantMixin,
    TimestampMixin,
)

# ── 枚举（与迁移 DDL 的 CHECK 约束保持同口径） ──────────────────────────────

OBJECT_CATEGORIES = ("entity", "skill", "action")
OBJECT_CATEGORY_ENTITY = "entity"
OBJECT_CATEGORY_SKILL = "skill"
OBJECT_CATEGORY_ACTION = "action"

ATTRIBUTE_DATA_TYPES = ("string", "text", "number", "date", "enum", "boolean")
ATTRIBUTE_TYPE_STRING = "string"
ATTRIBUTE_TYPE_TEXT = "text"
ATTRIBUTE_TYPE_ENUM = "enum"

RELATION_CARDINALITIES = (
    "one_to_one", "one_to_many", "many_to_one", "many_to_many", "custom",
)

CONSTRAINT_TARGET_TYPES = ("object", "attribute", "relation")
CONSTRAINT_TARGET_OBJECT = "object"
CONSTRAINT_TARGET_ATTRIBUTE = "attribute"
CONSTRAINT_TARGET_RELATION = "relation"

CONSTRAINT_TYPES = (
    "mutually_exclusive", "value_range", "unique", "required", "custom",
    "cardinality", "relation_validity", "enum",
)
CONSTRAINT_TYPE_REQUIRED = "required"
CONSTRAINT_TYPE_UNIQUE = "unique"
CONSTRAINT_TYPE_VALUE_RANGE = "value_range"
CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE = "mutually_exclusive"
CONSTRAINT_TYPE_CUSTOM = "custom"
CONSTRAINT_TYPE_CARDINALITY = "cardinality"
CONSTRAINT_TYPE_RELATION_VALIDITY = "relation_validity"
CONSTRAINT_TYPE_ENUM = "enum"

DEFINITION_STATUSES = ("active", "inactive")
DEFINITION_STATUS_ACTIVE = "active"
DEFINITION_STATUS_INACTIVE = "inactive"



class OntologyObjectDef(
    TenantMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base,
):
    """对象定义（业务实体 / 内置 Skill / 内置 Action）。"""

    __tablename__ = "ontology_object_defs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    code = Column(String(128), nullable=False)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=True)
    category = Column(
        String(16), nullable=False, default=OBJECT_CATEGORY_ENTITY,
        server_default=sa_text("'entity'"),
    )
    requirement = Column(Text, nullable=True)
    #: 父类编码数组；对象自身字段，独立存储（不写公理表）。
    parent_codes = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    is_builtin = Column(
        Boolean, nullable=False, default=False, server_default=sa_text("false"),
    )
    sort_order = Column(
        Integer, nullable=False, default=0, server_default=sa_text("0"),
    )
    #: 兼容透传字段：aliases / extraction_skills / coverage / status /
    #: source_object_id 等。
    extras = Column(
        JSONB, nullable=False, default=dict,
        server_default=sa_text("'{}'::jsonb"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "description": self.description or "",
            "category": self.category or OBJECT_CATEGORY_ENTITY,
            "requirement": self.requirement or "",
            "parent_codes": list(self.parent_codes or []),
            "aliases": [
                str(a).strip()
                for a in ((self.extras or {}).get("aliases") or [])
                if str(a).strip()
            ],
            "is_builtin": bool(self.is_builtin),
            "sort_order": int(self.sort_order or 0),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class OntologyAttributeDef(
    TenantMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base,
):
    """属性定义（对象内编码唯一）。"""

    __tablename__ = "ontology_attribute_defs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    object_id = Column(String(64), nullable=False, index=True)
    code = Column(String(128), nullable=False)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=True)
    data_type = Column(
        String(16), nullable=False, default="string",
        server_default=sa_text("'string'"),
    )
    required = Column(
        Boolean, nullable=False, default=False, server_default=sa_text("false"),
    )
    #: 内置属性（Skill / Action 契约属性）：创建 KB 即种入，不可改 / 删。
    is_builtin = Column(
        Boolean, nullable=False, default=False, server_default=sa_text("false"),
    )
    #: 父属性引用数组（"对象编码.属性编码"）；属性自身字段，独立存储。
    parent_attributes = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    enum_values = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    sort_order = Column(
        Integer, nullable=False, default=0, server_default=sa_text("0"),
    )
    #: 兼容透传字段：is_primary_key / physical_name / role / unit / grain /
    #: values / semantic_sources / semantic_conflicts / source_attribute_id。
    extras = Column(
        JSONB, nullable=False, default=dict,
        server_default=sa_text("'{}'::jsonb"),
    )

    def to_dict(self) -> dict:
        extras = self.extras if isinstance(self.extras, dict) else {}
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "description": self.description or "",
            "data_type": self.data_type or "string",
            "required": bool(self.required),
            "parent_attributes": list(self.parent_attributes or []),
            "enum_values": list(self.enum_values or []),
            "sort_order": int(self.sort_order or 0),
            "is_primary_key": bool(extras.get("is_primary_key", False)),
            "is_builtin": bool(self.is_builtin),
        }


class OntologyRelationDef(
    TenantMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base,
):
    """关系定义（KB 内编码唯一、不可改）。"""

    __tablename__ = "ontology_relation_defs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    code = Column(String(128), nullable=False)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=True)
    source_codes = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    target_codes = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    cardinality = Column(
        String(16), nullable=False, default="custom",
        server_default=sa_text("'custom'"),
    )
    inverse_code = Column(String(128), nullable=True)
    enabled = Column(
        Boolean, nullable=False, default=True, server_default=sa_text("true"),
    )
    sort_order = Column(
        Integer, nullable=False, default=0, server_default=sa_text("0"),
    )
    #: 兼容透传字段：aliases / source_column / target_column / origin /
    #: legacy_inverse_of / status 等。
    extras = Column(
        JSONB, nullable=False, default=dict,
        server_default=sa_text("'{}'::jsonb"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "description": self.description or "",
            "source_codes": list(self.source_codes or []),
            "target_codes": list(self.target_codes or []),
            "cardinality": self.cardinality or "custom",
            "inverse_code": self.inverse_code or None,
            "enabled": bool(self.enabled),
            "sort_order": int(self.sort_order or 0),
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class OntologyConstraintDef(
    TenantMixin, TimestampMixin, SoftDeleteMixin, AuditMixin, Base,
):
    """约束定义（KB 内名称唯一）。"""

    __tablename__ = "ontology_constraint_defs"
    __table_args__ = {"schema": "knowledge_base"}

    id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    knowledge_base_id = Column(String(128), nullable=False, index=True)
    name = Column(String(128), nullable=False)
    target_type = Column(String(16), nullable=False)
    targets = Column(
        JSONB, nullable=False, default=list,
        server_default=sa_text("'[]'::jsonb"),
    )
    constraint_type = Column(String(32), nullable=False)
    status = Column(
        String(16), nullable=False, default=DEFINITION_STATUS_ACTIVE,
        server_default=sa_text("'active'"),
    )
    expression = Column(Text, nullable=True)
    suggestion = Column(Text, nullable=True)
    #: 兼容透传字段：target_label / enabled（旧）/ legacy_constraint_type 等。
    extras = Column(
        JSONB, nullable=False, default=dict,
        server_default=sa_text("'{}'::jsonb"),
    )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "target_type": self.target_type,
            "targets": list(self.targets or []),
            "constraint_type": self.constraint_type,
            "status": self.status or DEFINITION_STATUS_ACTIVE,
            "expression": self.expression or "",
            "suggestion": self.suggestion or "",
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


__all__ = [
    "OntologyObjectDef",
    "OntologyAttributeDef",
    "OntologyRelationDef",
    "OntologyConstraintDef",
    "OBJECT_CATEGORIES",
    "OBJECT_CATEGORY_ENTITY",
    "OBJECT_CATEGORY_SKILL",
    "OBJECT_CATEGORY_ACTION",
    "ATTRIBUTE_DATA_TYPES",
    "ATTRIBUTE_TYPE_STRING",
    "ATTRIBUTE_TYPE_TEXT",
    "ATTRIBUTE_TYPE_ENUM",
    "RELATION_CARDINALITIES",
    "CONSTRAINT_TARGET_TYPES",
    "CONSTRAINT_TARGET_OBJECT",
    "CONSTRAINT_TARGET_ATTRIBUTE",
    "CONSTRAINT_TARGET_RELATION",
    "CONSTRAINT_TYPES",
    "CONSTRAINT_TYPE_REQUIRED",
    "CONSTRAINT_TYPE_UNIQUE",
    "CONSTRAINT_TYPE_VALUE_RANGE",
    "CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE",
    "CONSTRAINT_TYPE_CUSTOM",
    "CONSTRAINT_TYPE_CARDINALITY",
    "CONSTRAINT_TYPE_RELATION_VALIDITY",
    "CONSTRAINT_TYPE_ENUM",
    "DEFINITION_STATUSES",
    "DEFINITION_STATUS_ACTIVE",
    "DEFINITION_STATUS_INACTIVE",
]
