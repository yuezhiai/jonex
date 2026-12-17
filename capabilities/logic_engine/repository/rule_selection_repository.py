"""规则冲突裁决仓储。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository

from ..models.rule_selection import LogicRuleSelection


class RuleSelectionRepository(BaseRepository[LogicRuleSelection]):
    model = LogicRuleSelection

    async def get_one(
        self, tenant_id: str, knowledge_base_id: str, rule_id: str, *, scope: str = "",
    ) -> Optional[LogicRuleSelection]:
        """裁决按 (KB, scope, rule_id) 取：同一 rule_id 在不同 scope 可以各自裁决。

        `scope=""` 时不加 scope 过滤，兼容还没回填的多 scope 存量数据。
        """
        stmt = select(LogicRuleSelection).where(
            LogicRuleSelection.tenant_id == tenant_id,
            LogicRuleSelection.knowledge_base_id == knowledge_base_id,
            LogicRuleSelection.rule_id == rule_id,
        )
        if scope:
            stmt = stmt.where(LogicRuleSelection.scope == scope)
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str, *, scope: str = "",
    ) -> Sequence[LogicRuleSelection]:
        stmt = select(LogicRuleSelection).where(
            LogicRuleSelection.tenant_id == tenant_id,
            LogicRuleSelection.knowledge_base_id == knowledge_base_id,
        )
        if scope:
            stmt = stmt.where(LogicRuleSelection.scope == scope)
        result = await self.session.execute(stmt)
        return result.scalars().all()


__all__ = ["RuleSelectionRepository"]
