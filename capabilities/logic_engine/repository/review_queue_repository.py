"""审查队列仓储：批次与 job（含 SKIP LOCKED 领取与过期回收）。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional, Sequence

from sqlalchemy import select, update

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..job_state import ACTIVE_STATUSES, FENCED_STATUSES
from ..models.review_queue import LogicBatch, LogicReviewJob


class BatchRepository(BaseRepository[LogicBatch]):
    model = LogicBatch

    async def list_by_kb(self, tenant_id: str, knowledge_base_id: str) -> Sequence[LogicBatch]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicBatch)
            .where(
                LogicBatch.tenant_id == tenant_id,
                LogicBatch.knowledge_base_id == knowledge_base_id,
            )
            .order_by(LogicBatch.created_at.desc())
        )
        return result.scalars().all()

    async def get_by_folder(
        self, tenant_id: str, knowledge_base_id: str, folder_id: str, *, scope: str | None = None,
    ) -> Optional[LogicBatch]:
        """目录 = 批次；同一目录在不同 scope 下是不同批次，所以 scope 参与匹配。"""
        tenant_id = require_tenant(tenant_id)
        stmt = select(LogicBatch).where(
            LogicBatch.tenant_id == tenant_id,
            LogicBatch.knowledge_base_id == knowledge_base_id,
            LogicBatch.folder_id == folder_id,
        )
        if scope is not None:
            stmt = stmt.where(LogicBatch.scope == scope)
        result = await self.session.execute(stmt)
        return result.scalars().first()


class ReviewJobRepository(BaseRepository[LogicReviewJob]):
    model = LogicReviewJob

    async def get_scoped(self, tenant_id: str, job_id: str) -> Optional[LogicReviewJob]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicReviewJob).where(
                LogicReviewJob.id == job_id,
                LogicReviewJob.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_active(self, tenant_id: str, batch_id: str) -> Optional[LogicReviewJob]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicReviewJob).where(
                LogicReviewJob.tenant_id == tenant_id,
                LogicReviewJob.batch_id == batch_id,
                LogicReviewJob.status.in_(tuple(ACTIVE_STATUSES)),
            )
        )
        return result.scalars().first()

    async def list_by_batch(self, tenant_id: str, batch_id: str) -> Sequence[LogicReviewJob]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicReviewJob)
            .where(
                LogicReviewJob.tenant_id == tenant_id,
                LogicReviewJob.batch_id == batch_id,
            )
            .order_by(LogicReviewJob.created_at.desc())
        )
        return result.scalars().all()

    async def claim_queued(
        self, limit: int = 1, *, skip_tenant_prefixes: Sequence[str] = (),
    ) -> Sequence[LogicReviewJob]:
        """领取 queued job：FOR UPDATE SKIP LOCKED，多 worker 不重复领。

        `skip_tenant_prefixes`：跳过这些前缀的租户。集成测试用真实库跑，测试租户
        （`tenant_logic_*`）的 job 一旦被常驻 worker 抢走，用例里 `claim_next` 就拿到
        None，表现为"随机某个用例说没有可领的 job"。部署侧用它把测试租户让出来。
        """
        stmt = (
            select(LogicReviewJob)
            .where(LogicReviewJob.status == "queued")
            .order_by(LogicReviewJob.created_at)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        for prefix in skip_tenant_prefixes:
            if prefix:
                stmt = stmt.where(~LogicReviewJob.tenant_id.startswith(prefix))
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def reclaim_stale(self, now: datetime, ttl_seconds: int) -> Sequence[str]:
        """心跳过期的执行阶段回到 queued；尝试次数用尽的置 failed。

        阶段状态全都要回收：只盯 capturing/running 会让物化或规划阶段卡死的 job
        永远留在 active 集里，同一批次再也起不了新 job（partial unique index 挡住）。
        """
        cutoff = now - timedelta(seconds=ttl_seconds)
        retry = (
            update(LogicReviewJob)
            .where(
                LogicReviewJob.status.in_(tuple(FENCED_STATUSES)),
                LogicReviewJob.heartbeat_at.isnot(None),
                LogicReviewJob.heartbeat_at < cutoff,
                LogicReviewJob.attempts < LogicReviewJob.max_attempts,
            )
            .values(status="queued", lease_id=None, error_code="lease_expired")
            .returning(LogicReviewJob.id)
        )
        retried = [row[0] for row in (await self.session.execute(retry)).all()]

        exhausted = (
            update(LogicReviewJob)
            .where(
                LogicReviewJob.status.in_(tuple(FENCED_STATUSES)),
                LogicReviewJob.heartbeat_at.isnot(None),
                LogicReviewJob.heartbeat_at < cutoff,
                LogicReviewJob.attempts >= LogicReviewJob.max_attempts,
            )
            .values(status="failed", lease_id=None, error_code="lease_expired_exhausted",
                    error_message="worker 心跳过期且重试次数用尽", finished_at=now)
            .returning(LogicReviewJob.id)
        )
        failed = [row[0] for row in (await self.session.execute(exhausted)).all()]
        return [*retried, *failed]
