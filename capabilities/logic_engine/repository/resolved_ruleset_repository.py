"""解析结果版本仓储：同一 (tenant, KB, scope) 只允许一个 published。"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select, update

from jonex_core.common.repository import BaseRepository

from ..models.resolved_ruleset_release import (
    STATUS_PUBLISHED,
    STATUS_SUPERSEDED,
    LogicResolvedRulesetRelease,
)


class ResolvedRulesetRepository(BaseRepository[LogicResolvedRulesetRelease]):
    model = LogicResolvedRulesetRelease

    async def get_published(
        self, tenant_id: str, knowledge_base_id: str, scope: str,
    ) -> Optional[LogicResolvedRulesetRelease]:
        result = await self.session.execute(
            select(LogicResolvedRulesetRelease).where(
                LogicResolvedRulesetRelease.tenant_id == tenant_id,
                LogicResolvedRulesetRelease.knowledge_base_id == knowledge_base_id,
                LogicResolvedRulesetRelease.scope == scope,
                LogicResolvedRulesetRelease.status == STATUS_PUBLISHED,
            )
        )
        return result.scalars().first()

    async def get_by_id(self, release_id: str) -> Optional[LogicResolvedRulesetRelease]:
        result = await self.session.execute(
            select(LogicResolvedRulesetRelease).where(
                LogicResolvedRulesetRelease.id == release_id,
            )
        )
        return result.scalars().first()

    async def list_by_scope(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, limit: int = 20,
    ) -> list[LogicResolvedRulesetRelease]:
        result = await self.session.execute(
            select(LogicResolvedRulesetRelease)
            .where(
                LogicResolvedRulesetRelease.tenant_id == tenant_id,
                LogicResolvedRulesetRelease.knowledge_base_id == knowledge_base_id,
                LogicResolvedRulesetRelease.scope == scope,
            )
            .order_by(LogicResolvedRulesetRelease.created_at.desc())
            .limit(limit)
        )
        return list(result.scalars().all())

    async def supersede_published(self, tenant_id: str, knowledge_base_id: str, scope: str) -> int:
        """把当前 published 置为 superseded（同一 scope 只应有一条）。"""
        result = await self.session.execute(
            update(LogicResolvedRulesetRelease)
            .where(
                LogicResolvedRulesetRelease.tenant_id == tenant_id,
                LogicResolvedRulesetRelease.knowledge_base_id == knowledge_base_id,
                LogicResolvedRulesetRelease.scope == scope,
                LogicResolvedRulesetRelease.status == STATUS_PUBLISHED,
            )
            .values(status=STATUS_SUPERSEDED)
        )
        return int(result.rowcount or 0)
