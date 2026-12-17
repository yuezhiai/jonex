"""规制发布版本仓储（append-only；只允许标记 superseded_by）。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository

from ..models.regulation_release import LogicRegulationRelease


class RegulationReleaseRepository(BaseRepository[LogicRegulationRelease]):
    model = LogicRegulationRelease

    async def list_active(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Sequence[LogicRegulationRelease]:
        """该 KB 下仍有效的发布版本（未被后续版本取代）。"""
        result = await self.session.execute(
            select(LogicRegulationRelease).where(
                LogicRegulationRelease.tenant_id == tenant_id,
                LogicRegulationRelease.knowledge_base_id == knowledge_base_id,
                LogicRegulationRelease.superseded_by.is_(None),
            )
            .order_by(LogicRegulationRelease.released_at.desc())
        )
        return result.scalars().all()

    async def list_by_regulation(
        self, tenant_id: str, regulation_id: str,
    ) -> Sequence[LogicRegulationRelease]:
        result = await self.session.execute(
            select(LogicRegulationRelease)
            .where(
                LogicRegulationRelease.tenant_id == tenant_id,
                LogicRegulationRelease.regulation_id == regulation_id,
            )
            .order_by(LogicRegulationRelease.release_version.desc())
        )
        return result.scalars().all()

    async def latest_for_regulation(
        self, tenant_id: str, regulation_id: str,
    ) -> Optional[LogicRegulationRelease]:
        rows = await self.list_by_regulation(tenant_id, regulation_id)
        return rows[0] if rows else None


__all__ = ["RegulationReleaseRepository"]
