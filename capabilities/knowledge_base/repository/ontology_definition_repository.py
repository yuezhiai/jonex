#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体定义层仓储。

四张定义表（对象 / 属性 / 关系 / 约束）的租户隔离读写，以及删除影响面与级联
所需的公理 / 推理规则查询。所有查询一律带 tenant_id + is_deleted = 0。
"""
from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import func, or_, select, text, update

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.ontology_axiom import OntologyAxiom
from ..models.ontology_definition import (
    OntologyAttributeDef,
    OntologyConstraintDef,
    OntologyObjectDef,
    OntologyRelationDef,
)
from ..models.ontology_reasoning_rule import OntologyReasoningRule

_DEFINITION_LOCK_PREFIX = "ontology:defs:"


def definition_lock_key(tenant_id: str, knowledge_base_id: str, scope: str = "write") -> str:
    """定义层事务级 advisory lock 键（按租户 + KB + 用途分槽）。"""
    return f"{_DEFINITION_LOCK_PREFIX}{scope}:{tenant_id}:{knowledge_base_id}"


async def acquire_definition_lock(
    session, tenant_id: str, knowledge_base_id: str, scope: str = "write",
) -> None:
    """在事务内获取 KB 级定义锁，防止并发写 / 投影互相覆盖。

    使用 `pg_advisory_xact_lock`：随事务提交 / 回滚自动释放，不需要显式解锁。
    """
    key = definition_lock_key(require_tenant(tenant_id), knowledge_base_id, scope)
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": key},
    )


def _naive_now() -> datetime:
    """TimestampMixin 使用无时区 DateTime；统一写 UTC-naive。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _lower(value: str) -> str:
    return str(value or "").strip().lower()


class OntologyObjectDefRepository(BaseRepository[OntologyObjectDef]):
    model = OntologyObjectDef

    async def list_by_kb(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        *,
        keyword: Optional[str] = None,
        category: Optional[str] = None,
    ) -> list[OntologyObjectDef]:
        tenant_id = require_tenant(tenant_id)
        conditions = [
            OntologyObjectDef.tenant_id == tenant_id,
            OntologyObjectDef.knowledge_base_id == knowledge_base_id,
            OntologyObjectDef.is_deleted == 0,
        ]
        if category:
            conditions.append(OntologyObjectDef.category == category)
        if keyword:
            like = f"%{keyword.strip().lower()}%"
            conditions.append(or_(
                func.lower(OntologyObjectDef.code).like(like),
                func.lower(OntologyObjectDef.name).like(like),
                func.lower(func.coalesce(OntologyObjectDef.description, "")).like(like),
            ))
        stmt = (
            select(OntologyObjectDef)
            .where(*conditions)
            .order_by(OntologyObjectDef.sort_order.asc(), OntologyObjectDef.code.asc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_by_code(
        self, tenant_id: str, knowledge_base_id: str, code: str,
    ) -> Optional[OntologyObjectDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyObjectDef).where(
            OntologyObjectDef.tenant_id == tenant_id,
            OntologyObjectDef.knowledge_base_id == knowledge_base_id,
            OntologyObjectDef.is_deleted == 0,
            func.lower(OntologyObjectDef.code) == _lower(code),
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_id_tenant(
        self, tenant_id: str, knowledge_base_id: str, object_id: str,
    ) -> Optional[OntologyObjectDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyObjectDef).where(
            OntologyObjectDef.id == object_id,
            OntologyObjectDef.tenant_id == tenant_id,
            OntologyObjectDef.knowledge_base_id == knowledge_base_id,
            OntologyObjectDef.is_deleted == 0,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


class OntologyAttributeDefRepository(BaseRepository[OntologyAttributeDef]):
    model = OntologyAttributeDef

    async def list_by_object(
        self, tenant_id: str, knowledge_base_id: str, object_id: str,
    ) -> list[OntologyAttributeDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyAttributeDef)
            .where(
                OntologyAttributeDef.tenant_id == tenant_id,
                OntologyAttributeDef.knowledge_base_id == knowledge_base_id,
                OntologyAttributeDef.object_id == object_id,
                OntologyAttributeDef.is_deleted == 0,
            )
            .order_by(
                OntologyAttributeDef.sort_order.asc(),
                OntologyAttributeDef.code.asc(),
            )
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[OntologyAttributeDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyAttributeDef)
            .where(
                OntologyAttributeDef.tenant_id == tenant_id,
                OntologyAttributeDef.knowledge_base_id == knowledge_base_id,
                OntologyAttributeDef.is_deleted == 0,
            )
            .order_by(
                OntologyAttributeDef.object_id.asc(),
                OntologyAttributeDef.sort_order.asc(),
                OntologyAttributeDef.code.asc(),
            )
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_by_code(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_id: str,
        code: str,
    ) -> Optional[OntologyAttributeDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyAttributeDef).where(
            OntologyAttributeDef.tenant_id == tenant_id,
            OntologyAttributeDef.knowledge_base_id == knowledge_base_id,
            OntologyAttributeDef.object_id == object_id,
            OntologyAttributeDef.is_deleted == 0,
            func.lower(OntologyAttributeDef.code) == _lower(code),
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_id_tenant(
        self, tenant_id: str, knowledge_base_id: str, attribute_id: str,
    ) -> Optional[OntologyAttributeDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyAttributeDef).where(
            OntologyAttributeDef.id == attribute_id,
            OntologyAttributeDef.tenant_id == tenant_id,
            OntologyAttributeDef.knowledge_base_id == knowledge_base_id,
            OntologyAttributeDef.is_deleted == 0,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


class OntologyRelationDefRepository(BaseRepository[OntologyRelationDef]):
    model = OntologyRelationDef

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[OntologyRelationDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyRelationDef)
            .where(
                OntologyRelationDef.tenant_id == tenant_id,
                OntologyRelationDef.knowledge_base_id == knowledge_base_id,
                OntologyRelationDef.is_deleted == 0,
            )
            .order_by(
                OntologyRelationDef.sort_order.asc(),
                OntologyRelationDef.code.asc(),
            )
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_by_code(
        self, tenant_id: str, knowledge_base_id: str, code: str,
    ) -> Optional[OntologyRelationDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyRelationDef).where(
            OntologyRelationDef.tenant_id == tenant_id,
            OntologyRelationDef.knowledge_base_id == knowledge_base_id,
            OntologyRelationDef.is_deleted == 0,
            func.lower(OntologyRelationDef.code) == _lower(code),
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_id_tenant(
        self, tenant_id: str, knowledge_base_id: str, relation_id: str,
    ) -> Optional[OntologyRelationDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyRelationDef).where(
            OntologyRelationDef.id == relation_id,
            OntologyRelationDef.tenant_id == tenant_id,
            OntologyRelationDef.knowledge_base_id == knowledge_base_id,
            OntologyRelationDef.is_deleted == 0,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


class OntologyConstraintDefRepository(BaseRepository[OntologyConstraintDef]):
    model = OntologyConstraintDef

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[OntologyConstraintDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyConstraintDef)
            .where(
                OntologyConstraintDef.tenant_id == tenant_id,
                OntologyConstraintDef.knowledge_base_id == knowledge_base_id,
                OntologyConstraintDef.is_deleted == 0,
            )
            .order_by(OntologyConstraintDef.name.asc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_by_id_tenant(
        self, tenant_id: str, knowledge_base_id: str, constraint_id: str,
    ) -> Optional[OntologyConstraintDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyConstraintDef).where(
            OntologyConstraintDef.id == constraint_id,
            OntologyConstraintDef.tenant_id == tenant_id,
            OntologyConstraintDef.knowledge_base_id == knowledge_base_id,
            OntologyConstraintDef.is_deleted == 0,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_name(
        self, tenant_id: str, knowledge_base_id: str, name: str,
    ) -> Optional[OntologyConstraintDef]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(OntologyConstraintDef).where(
            OntologyConstraintDef.tenant_id == tenant_id,
            OntologyConstraintDef.knowledge_base_id == knowledge_base_id,
            OntologyConstraintDef.name == name,
            OntologyConstraintDef.is_deleted == 0,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


class OntologyDefinitionAuxRepository:
    """定义层级联删除需要的公理 / 推理规则查询与软删（不参与投影）。"""

    def __init__(self, session):
        self.session = session

    async def list_axioms(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[OntologyAxiom]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyAxiom)
            .where(
                OntologyAxiom.tenant_id == tenant_id,
                OntologyAxiom.knowledge_base_id == knowledge_base_id,
                OntologyAxiom.is_deleted == 0,
            )
            .order_by(OntologyAxiom.created_at.asc(), OntologyAxiom.axiom_key.asc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def soft_delete_axioms(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        axiom_keys: Iterable[str],
        user_id: Optional[str] = None,
    ) -> int:
        keys = [str(k) for k in axiom_keys if str(k or "").strip()]
        if not keys:
            return 0
        tenant_id = require_tenant(tenant_id)
        values = {"is_deleted": 1, "updated_at": _naive_now()}
        if user_id:
            values["updated_by"] = user_id
        stmt = (
            update(OntologyAxiom)
            .where(
                OntologyAxiom.tenant_id == tenant_id,
                OntologyAxiom.knowledge_base_id == knowledge_base_id,
                OntologyAxiom.axiom_key.in_(keys),
                OntologyAxiom.is_deleted == 0,
            )
            .values(**values)
        )
        result = await self.session.execute(stmt)
        return int(result.rowcount or 0)

    async def list_rules(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[OntologyReasoningRule]:
        tenant_id = require_tenant(tenant_id)
        stmt = (
            select(OntologyReasoningRule)
            .where(
                OntologyReasoningRule.tenant_id == tenant_id,
                OntologyReasoningRule.knowledge_base_id == knowledge_base_id,
                OntologyReasoningRule.is_deleted == 0,
            )
            .order_by(
                OntologyReasoningRule.created_at.asc(),
                OntologyReasoningRule.rule_key.asc(),
            )
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def soft_delete_rules(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        rule_keys: Iterable[str],
        user_id: Optional[str] = None,
    ) -> int:
        keys = [str(k) for k in rule_keys if str(k or "").strip()]
        if not keys:
            return 0
        tenant_id = require_tenant(tenant_id)
        values = {"is_deleted": 1, "updated_at": _naive_now()}
        if user_id:
            values["updated_by"] = user_id
        stmt = (
            update(OntologyReasoningRule)
            .where(
                OntologyReasoningRule.tenant_id == tenant_id,
                OntologyReasoningRule.knowledge_base_id == knowledge_base_id,
                OntologyReasoningRule.rule_key.in_(keys),
                OntologyReasoningRule.is_deleted == 0,
            )
            .values(**values)
        )
        result = await self.session.execute(stmt)
        return int(result.rowcount or 0)


__all__ = [
    "OntologyObjectDefRepository",
    "OntologyAttributeDefRepository",
    "OntologyRelationDefRepository",
    "OntologyConstraintDefRepository",
    "OntologyDefinitionAuxRepository",
    "acquire_definition_lock",
    "definition_lock_key",
]
