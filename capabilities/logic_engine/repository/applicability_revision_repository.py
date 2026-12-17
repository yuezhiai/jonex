"""适用范围版本仓储：同一 (tenant, KB, scope) 只允许一个 active。"""

from __future__ import annotations

from typing import Optional

from sqlalchemy import select, update

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.applicability_revision import (
    STATUS_ACTIVE,
    STATUS_SUPERSEDED,
    LogicApplicabilityRevision,
)


class ApplicabilityRevisionRepository(BaseRepository[LogicApplicabilityRevision]):
    model = LogicApplicabilityRevision

    async def get_active(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, for_update: bool = False,
    ) -> Optional[LogicApplicabilityRevision]:
        stmt = select(LogicApplicabilityRevision).where(
            LogicApplicabilityRevision.tenant_id == require_tenant(tenant_id),
            LogicApplicabilityRevision.knowledge_base_id == knowledge_base_id,
            LogicApplicabilityRevision.scope == scope,
            LogicApplicabilityRevision.status == STATUS_ACTIVE,
        )
        if for_update:
            # 并发发布必须串行化：两个请求同时读到"没有 active"会各插一条，
            # 靠部分唯一索引兜底只会把数据库约束错误泄漏给调用方。
            stmt = stmt.with_for_update()
        result = await self.session.execute(stmt)
        return result.scalars().first()

    async def get_by_id(self, revision_id: str) -> Optional[LogicApplicabilityRevision]:
        result = await self.session.execute(
            select(LogicApplicabilityRevision).where(LogicApplicabilityRevision.id == revision_id)
        )
        return result.scalars().first()

    async def find_by_hash(
        self, tenant_id: str, knowledge_base_id: str, scope: str, revision_hash: str,
    ) -> Optional[LogicApplicabilityRevision]:
        result = await self.session.execute(
            select(LogicApplicabilityRevision)
            .where(
                LogicApplicabilityRevision.tenant_id == tenant_id,
                LogicApplicabilityRevision.knowledge_base_id == knowledge_base_id,
                LogicApplicabilityRevision.scope == scope,
                LogicApplicabilityRevision.applicability_revision_hash == revision_hash,
            )
            .order_by(LogicApplicabilityRevision.created_at.desc())
        )
        return result.scalars().first()

    async def supersede_active(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, superseded_by: str,
    ) -> int:
        result = await self.session.execute(
            update(LogicApplicabilityRevision)
            .where(
                LogicApplicabilityRevision.tenant_id == require_tenant(tenant_id),
                LogicApplicabilityRevision.knowledge_base_id == knowledge_base_id,
                LogicApplicabilityRevision.scope == scope,
                LogicApplicabilityRevision.status == STATUS_ACTIVE,
            )
            .values(status=STATUS_SUPERSEDED, superseded_by=superseded_by)
        )
        return int(result.rowcount or 0)
