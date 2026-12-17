"""快照与输入副本仓储（append-only：只允许 INSERT / SELECT）。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.review_snapshot import LogicReviewInput, LogicReviewSnapshot


class SnapshotRepository(BaseRepository[LogicReviewSnapshot]):
    model = LogicReviewSnapshot

    async def get_scoped(self, tenant_id: str, snapshot_id: str) -> Optional[LogicReviewSnapshot]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicReviewSnapshot).where(
                LogicReviewSnapshot.id == snapshot_id,
                LogicReviewSnapshot.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_job(self, tenant_id: str, job_id: str) -> Sequence[LogicReviewSnapshot]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicReviewSnapshot)
            .where(
                LogicReviewSnapshot.tenant_id == tenant_id,
                LogicReviewSnapshot.job_id == job_id,
            )
            .order_by(LogicReviewSnapshot.created_at.desc())
        )
        return result.scalars().all()


class InputRepository(BaseRepository[LogicReviewInput]):
    model = LogicReviewInput

    async def list_by_snapshot(self, snapshot_id: str) -> Sequence[LogicReviewInput]:
        result = await self.session.execute(
            select(LogicReviewInput)
            .where(LogicReviewInput.snapshot_id == snapshot_id)
            .order_by(LogicReviewInput.file_name)
        )
        return result.scalars().all()
