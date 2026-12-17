"""规则来源 binding 仓储：按 scope 读出参与解析的 release，并支持发布时原地切换。"""

from __future__ import annotations

from datetime import datetime
from typing import Optional, Sequence

from sqlalchemy import delete, select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.rule_source_binding import LogicRuleSourceBinding


class RuleSourceBindingRepository(BaseRepository[LogicRuleSourceBinding]):
    model = LogicRuleSourceBinding

    async def list_by_scope(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, enabled_only: bool = True,
    ) -> Sequence[LogicRuleSourceBinding]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(LogicRuleSourceBinding).where(
            LogicRuleSourceBinding.tenant_id == tenant_id,
            LogicRuleSourceBinding.knowledge_base_id == knowledge_base_id,
            LogicRuleSourceBinding.scope == scope,
        )
        if enabled_only:
            stmt = stmt.where(LogicRuleSourceBinding.enabled.is_(True))
        result = await self.session.execute(stmt.order_by(LogicRuleSourceBinding.regulation_id))
        return result.scalars().all()

    async def list_scopes(self, tenant_id: str, knowledge_base_id: str) -> list[str]:
        """该 KB 已有 binding 的 scope 列表（前端选 scope、批次校验用）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRuleSourceBinding.scope)
            .where(
                LogicRuleSourceBinding.tenant_id == tenant_id,
                LogicRuleSourceBinding.knowledge_base_id == knowledge_base_id,
                LogicRuleSourceBinding.enabled.is_(True),
            )
            .distinct()
        )
        return sorted({row[0] for row in result.all() if row[0]})

    async def get_by_regulation(
        self, tenant_id: str, knowledge_base_id: str, scope: str, regulation_id: str,
    ) -> Optional[LogicRuleSourceBinding]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRuleSourceBinding).where(
                LogicRuleSourceBinding.tenant_id == tenant_id,
                LogicRuleSourceBinding.knowledge_base_id == knowledge_base_id,
                LogicRuleSourceBinding.scope == scope,
                LogicRuleSourceBinding.regulation_id == regulation_id,
            )
        )
        return result.scalar_one_or_none()

    async def point_to_release(
        self,
        *,
        binding_id: str,
        tenant_id: str,
        knowledge_base_id: str,
        scope: str,
        regulation_id: str,
        regulation_release_id: str,
        activated_by: str = "",
    ) -> LogicRuleSourceBinding:
        """把这条规制的 binding 指向给定 release（不存在则新建）。

        发布新版本时必须在同一事务里调用它：只写 release 不改 binding 时，
        执行仍会用旧 release，而且不会报错。
        """
        existing = await self.get_by_regulation(tenant_id, knowledge_base_id, scope, regulation_id)
        if existing is None:
            return await self.create(
                id=binding_id,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                regulation_id=regulation_id,
                regulation_release_id=regulation_release_id,
                enabled=True,
                activated_by=activated_by,
                activated_at=datetime.now(),
            )
        existing.regulation_release_id = regulation_release_id
        # 重新激活：停用过的 binding 再次指向新 release 时恢复 enabled
        existing.enabled = True
        existing.deactivated_at = None
        existing.activated_by = activated_by or existing.activated_by
        existing.activated_at = datetime.now()
        return existing

    async def delete_by_regulation(self, tenant_id: str, regulation_id: str) -> int:
        """规制被删时收掉它的 binding（release 是 append-only，删不掉）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            delete(LogicRuleSourceBinding).where(
                LogicRuleSourceBinding.tenant_id == tenant_id,
                LogicRuleSourceBinding.regulation_id == regulation_id,
            )
        )
        return int(result.rowcount or 0)

    async def set_enabled(
        self, tenant_id: str, knowledge_base_id: str, scope: str, regulation_id: str, enabled: bool,
        *, activated_by: str = "",
    ) -> Optional[LogicRuleSourceBinding]:
        existing = await self.get_by_regulation(tenant_id, knowledge_base_id, scope, regulation_id)
        if existing is None:
            return None
        existing.enabled = enabled
        existing.deactivated_at = None if enabled else datetime.now()
        if enabled:
            existing.activated_by = activated_by or existing.activated_by
            existing.activated_at = datetime.now()
        return existing


__all__ = ["RuleSourceBindingRepository"]
