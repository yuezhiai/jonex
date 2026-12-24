"""审查队列服务：批次、入队、领取、心跳与收尾（执行计划 §3.2）。

本层只做**队列与租约语义**，不做真正的审查执行（输入捕获与规则执行在 J4 之后接）。
结果写入一律过 `assert_fence`：失去 lease 的 worker 不得发布任何状态。
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional, Sequence

from jonex_core.common import get_logger
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import ResourceNotFoundError
from jonex_core.common.exceptions import InvalidParameterError
from jonex_core.common.exceptions import ResourceConflictError
from jonex_core.common.tenant import require_tenant

from ..job_state import (
    DEFAULT_LEASE_TTL_SECONDS,
    DEFAULT_MAX_ATTEMPTS,
    STAGE_ORDER,
    STATUS_FAILED,
    STATUS_QUEUED,
    STATUS_SUCCEEDED,
    assert_fence,
    assert_transition,
    next_status_after_finish,
    resume_stage,
    should_retry,
)
from ..repository.review_queue_repository import BatchRepository, ReviewJobRepository

logger = get_logger("logic_engine.queue")


def _bucket_counts(documents: list[dict]) -> dict:
    """把材料按「待审核 / 审核中 / 待复核 / 已完成 / 审核失败」分桶（一行材料 = 一个任务）。

    口径与界面标签一致：overall 是这一份材料自己的结论（pass/reject 都算已完成，
    manual_review 待复核）；没有跑过 = 待审核；run 还在跑 = 审核中；run 失败 = 审核失败。
    """
    counts = {"total": 0, "pending": 0, "reviewing": 0, "manual_review": 0, "completed": 0, "failed": 0}
    for row in documents:
        counts["total"] += 1
        run = row.get("last_run") or {}
        status = str(run.get("status") or "")
        overall = str(run.get("overall") or "")
        if status in ("running", "queued"):
            counts["reviewing"] += 1
        elif status in ("failed", "cancelled"):
            counts["failed"] += 1
        elif overall in ("pass", "reject"):
            counts["completed"] += 1
        elif overall == "manual_review":
            counts["manual_review"] += 1
        else:
            counts["pending"] += 1
    return counts


class ReviewQueueService:
    """批次与 durable job 的读写。"""

    def __init__(self, session_cm=get_db_session, lease_ttl_seconds: int = DEFAULT_LEASE_TTL_SECONDS) -> None:
        self._session_cm = session_cm
        self._lease_ttl = lease_ttl_seconds

    async def create_batch(
        self, tenant_id: str, knowledge_base_id: str, *, scope: str = "",
        folder_id: str = "", name: str = "",
    ) -> dict:
        """建批次：一个批次只属于一个 (tenant, KB, scope)。

        多 scope 的 KB 必须显式给 scope —— 之前靠"合并后取最新来源的 scope"推断，
        会让不同 scope 的规制混在同一次审查里。
        """
        tenant_id = require_tenant(tenant_id)
        # 空 folder_id 在 KB 侧等于「不按目录过滤」→ 会把整个知识库的文档全拉进批次。
        # 实测踩过：真标签批次把别的文档一起纳入，事实互相串（129 条观测里混着多个产品）。
        if not str(folder_id or "").strip():
            raise InvalidParameterError(
                message="批次必须指定目录（空目录会把整个知识库都纳入审查）",
                details={"knowledge_base_id": knowledge_base_id},
            )
        async with self._session_cm() as session:
            repo = BatchRepository(session)
            known_scopes = await self._known_scopes(session, tenant_id, knowledge_base_id)
            scope = str(scope or "").strip()
            if not scope:
                if len(known_scopes) == 1:
                    # 单 scope KB 自动预填，但仍要求调用方显式提交（前端会带上）
                    scope = known_scopes[0]
                elif known_scopes:
                    raise InvalidParameterError(
                        message="该知识库有多种 scope，创建批次必须指定 scope",
                        details={"knowledge_base_id": knowledge_base_id, "scopes": known_scopes},
                    )
                else:
                    raise InvalidParameterError(
                        message="该知识库还没有已启用的规则来源，请先发布规制再创建批次",
                        details={"knowledge_base_id": knowledge_base_id},
                    )
            elif known_scopes and scope not in known_scopes:
                raise InvalidParameterError(
                    message=f"scope 不属于该知识库: {scope}",
                    details={"knowledge_base_id": knowledge_base_id, "scopes": known_scopes},
                )

            existing = await repo.get_by_folder(
                tenant_id, knowledge_base_id, folder_id, scope=scope,
            ) if folder_id else None
            if existing is not None:
                return existing.to_dict()
            row = await repo.create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                scope=scope,
                folder_id=folder_id,
                name=name or folder_id or "default",
                status="idle",
            )
            await session.commit()
            return row.to_dict()

    async def rename_batch(self, tenant_id: str, batch_id: str, name: str) -> dict:
        """重命名批次（只改显示名，不动目录/folder 归属）。"""
        tenant_id = require_tenant(tenant_id)
        clean = str(name or "").strip()
        if not clean:
            raise InvalidParameterError(message="批次名称不能为空")
        async with self._session_cm() as session:
            row = await BatchRepository(session).get_by_id(batch_id, tenant_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"批次不存在: {batch_id}", details={"batch_id": batch_id},
                )
            row.name = clean
            await session.commit()
            return row.to_dict()

    async def delete_batch(self, tenant_id: str, batch_id: str) -> dict:
        """删除批次：有正在跑的 job 时拒绝；历史运行/快照账本保留。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            row = await BatchRepository(session).get_by_id(batch_id, tenant_id)
            if row is None:
                raise ResourceNotFoundError(
                    message=f"批次不存在: {batch_id}", details={"batch_id": batch_id},
                )
            active = await ReviewJobRepository(session).get_active(tenant_id, batch_id)
            if active is not None:
                raise ResourceConflictError(
                    message="该批次还有正在执行的审查任务，请等它结束后再删除",
                    details={"batch_id": batch_id, "job_id": active.id},
                )
            await session.delete(row)
            await session.commit()
        return {"deleted": True, "batch_id": batch_id}

    async def refresh_facts(self, tenant_id: str, batch_id: str) -> dict:
        """强制刷新事实：重新入队一次审查。

        观测账本是 append-only（按 snapshot 隔离，不能删）；新 job 会新建一份快照，
        新快照下的事实在执行时重新抽取 —— 这就是「强制刷新事实」；旧快照的结论仍可回放。
        """
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            batch = await BatchRepository(session).get_by_id(batch_id, tenant_id)
            if batch is None:
                raise ResourceNotFoundError(
                    message=f"批次不存在: {batch_id}", details={"batch_id": batch_id},
                )
        job = await self.enqueue(tenant_id, batch_id)
        return {"batch_id": batch_id, "job": job}

    @staticmethod
    async def _known_scopes(session, tenant_id: str, knowledge_base_id: str) -> list[str]:
        """该 KB 已知的 scope：优先取来源 binding，其次取领域绑定。"""
        from ..repository.logic_config_repository import DomainRepository
        from ..repository.rule_source_binding_repository import RuleSourceBindingRepository

        scopes = await RuleSourceBindingRepository(session).list_scopes(tenant_id, knowledge_base_id)
        if scopes:
            return scopes
        domains = await DomainRepository(session).list_by_kb(tenant_id, knowledge_base_id)
        return sorted({row.scope for row in domains if getattr(row, "scope", "")})

    async def list_batches(self, tenant_id: str, knowledge_base_id: str) -> list[dict]:
        async with self._session_cm() as session:
            rows = await BatchRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            return [row.to_dict() for row in rows]

    async def material_summary(self, tenant_id: str, knowledge_base_id: str) -> dict:
        """材料口径的批次汇总：每个批次多少材料、多少待复核、多少失败 + 全库合计。

        与工作台列表同一出处（DocumentPlanStateService），否则统计条和列表会各说一套。
        """
        from .document_plan_state_service import DocumentPlanStateService

        tenant_id = require_tenant(tenant_id)
        batches = await self.list_batches(tenant_id, knowledge_base_id)
        planner = DocumentPlanStateService()
        items: list[dict] = []
        totals = {"total": 0, "pending": 0, "reviewing": 0, "manual_review": 0, "completed": 0, "failed": 0}
        for batch in batches:
            states = await planner.list_documents(
                tenant_id, knowledge_base_id,
                scope=batch.get("scope") or "", folder_id=batch.get("folder_id") or "",
            )
            counts = _bucket_counts(states.get("documents") or [])
            for key, value in counts.items():
                totals[key] = totals.get(key, 0) + value
            items.append({**batch, "counts": counts})
        return {"batches": items, "totals": totals}

    async def enqueue(self, tenant_id: str, batch_id: str) -> dict:
        """入队：已有 active job 时只递增 requested_generation（不建 merged-job 链）。"""
        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            jobs = ReviewJobRepository(session)
            active = await jobs.get_active(tenant_id, batch_id)
            if active is not None:
                active.requested_generation = (active.requested_generation or 0) + 1
                await session.commit()
                return active.to_dict()
            batch = await BatchRepository(session).get_by_id(batch_id, tenant_id)
            if batch is None:
                raise ResourceNotFoundError(
                    message=f"批次不存在: {batch_id}", details={"batch_id": batch_id},
                )
            job = await jobs.create(
                id=uuid.uuid4().hex,
                tenant_id=tenant_id,
                knowledge_base_id=batch.knowledge_base_id,
                scope=batch.scope,
                batch_id=batch_id,
                status=STATUS_QUEUED,
                attempts=0,
                max_attempts=DEFAULT_MAX_ATTEMPTS,
                requested_generation=1,
                processed_generation=0,
            )
            batch.status = "queued"
            await session.commit()
            return job.to_dict()

    async def get_job(self, tenant_id: str, job_id: str) -> dict:
        async with self._session_cm() as session:
            row = await ReviewJobRepository(session).get_scoped(tenant_id, job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            return row.to_dict()

    async def list_jobs(self, tenant_id: str, batch_id: str) -> list[dict]:
        async with self._session_cm() as session:
            rows = await ReviewJobRepository(session).list_by_batch(tenant_id, batch_id)
            return [row.to_dict() for row in rows]

    async def list_runs(self, tenant_id: str, batch_id: str) -> list[dict]:
        """批次的审查运行历史（新 → 旧）。审核次数选择 / 回看历史用。"""
        from sqlalchemy import select as _select

        from ..models.review_ledger import LogicReviewRun

        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            rows = (await session.execute(
                _select(LogicReviewRun)
                .where(
                    LogicReviewRun.tenant_id == tenant_id,
                    LogicReviewRun.batch_id == batch_id,
                    LogicReviewRun.kind == "review",
                )
                .order_by(LogicReviewRun.created_at.desc())
            )).scalars().all()
        return [
            {
                "id": row.id,
                "batch_id": row.batch_id,
                "job_id": row.job_id,
                "snapshot_id": row.snapshot_id,
                "status": row.status,
                "overall": row.overall,
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in rows
        ]

    async def latest_report(self, tenant_id: str, batch_id: str) -> dict:
        """批次最新一次已完成 run 的报告（前端只读页用）。"""
        from sqlalchemy import select as _select

        from ..models.review_ledger import LogicReviewRun

        tenant_id = require_tenant(tenant_id)
        async with self._session_cm() as session:
            result = await session.execute(
                _select(LogicReviewRun)
                .where(
                    LogicReviewRun.tenant_id == tenant_id,
                    LogicReviewRun.batch_id == batch_id,
                )
                .order_by(LogicReviewRun.created_at.desc())
                .limit(1)
            )
            row = result.scalars().first()
            if row is None:
                return {"batch_id": batch_id, "report": None}
            data = row.to_dict()
            data["created_at"] = row.created_at.isoformat() if row.created_at else None
        # 人工改判在读取时叠加（自动结论保留在 auto_*）：报告页 / 材料列表 / 结果页同一口径
        from .fact_decision_service import FactDecisionService, apply_decisions_to_run

        events = await FactDecisionService(session_cm=self._session_cm).list_for_run(
            tenant_id, str(data.get("id") or ""),
        )
        if events:
            data = apply_decisions_to_run(data, events)
        # 报告读侧补全：规则出处 / 来源定位 / 文档分类 / warnings（不改账本）
        from .report_enrichment import enrich_report

        data = await enrich_report(tenant_id, data, session_cm=self._session_cm)
        return {"batch_id": batch_id, "report": data}

    async def claim_next(
        self, worker_id: str, *, skip_tenant_prefixes: Sequence[str] = (),
    ) -> Optional[dict]:
        """领取一个 queued job（跨租户；先回收过期租约）。没有可领的返回 None。"""
        now = datetime.now()
        async with self._session_cm() as session:
            repo = ReviewJobRepository(session)
            await repo.reclaim_stale(now, self._lease_ttl)
            jobs = await repo.claim_queued(limit=1, skip_tenant_prefixes=skip_tenant_prefixes)
            if not jobs:
                await session.commit()
                return None
            job = jobs[0]
            # 重试从失败的那一段起跑：装进 status 的是阶段本身，不是笼统的 capturing ——
            # 已冻结快照、已物化证据、已校验计划的 job 不该再从捕获重来一遍。
            target = resume_stage(job.stage)
            assert_transition(job.status, target, job_id=job.id)
            job.status = target
            job.stage = target
            job.lease_id = uuid.uuid4().hex
            job.heartbeat_at = now
            job.started_at = now
            job.attempts = (job.attempts or 0) + 1
            await session.commit()
            payload = job.to_dict()
            payload["worker_id"] = worker_id
            return payload

    async def heartbeat(self, job_id: str, lease_id: str, *, tenant_id: Optional[str] = None) -> dict:
        async with self._session_cm() as session:
            repo = ReviewJobRepository(session)
            row = await repo.get_by_id_shared(job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            if tenant_id:
                require_tenant(tenant_id)
            assert_fence(
                job_status=row.status, job_lease=row.lease_id, presented_lease=lease_id, job_id=job_id,
            )
            row.heartbeat_at = datetime.now()
            await session.commit()
            return row.to_dict()

    async def enter_stage(self, job_id: str, lease_id: str, stage: str) -> dict:
        """推进到某个执行阶段：status 与 stage 一起写，顺带续一次心跳。

        阶段推进同样走 fencing —— 被回收的 worker 不能把「已经跑到 planning」的
        job 写回 capturing_inputs，否则下一个 worker 会重做冻结那一段。
        """
        if stage not in STAGE_ORDER:
            raise InvalidParameterError(
                message=f"未知的执行阶段: {stage}", details={"job_id": job_id, "stage": stage},
            )
        async with self._session_cm() as session:
            repo = ReviewJobRepository(session)
            row = await repo.get_by_id_shared(job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            assert_fence(
                job_status=row.status, job_lease=row.lease_id, presented_lease=lease_id, job_id=job_id,
            )
            # 已在目标阶段：只续心跳（重试从同一段起跑时不该被自己的断言挡住）
            if row.status != stage:
                assert_transition(row.status, stage, job_id=job_id)
                row.status = stage
            row.stage = stage
            row.heartbeat_at = datetime.now()
            await session.commit()
            # 阶段迁移留一条日志：中断的 job 到底走到哪一段，日志和库要对得上
            logger.info("job %s 进入阶段 %s", job_id, stage)
            return row.to_dict()

    async def attach_run(self, job_id: str, lease_id: str, run_id: str) -> dict:
        """把本次运行的 run_id 挂到 job 上（物化阶段之前）。

        观测表的 `run_id` 非空，所以物化前就得知道它；写回 job（而不是等 finish）
        是为了让同一 job 的重试沿用同一个 run —— 否则账本里会出现两批指向不同 run
        的观测，回放按 run_id 取数时只能看到一半。
        """
        async with self._session_cm() as session:
            repo = ReviewJobRepository(session)
            row = await repo.get_by_id_shared(job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            assert_fence(
                job_status=row.status, job_lease=row.lease_id, presented_lease=lease_id, job_id=job_id,
            )
            if not row.run_id:
                row.run_id = run_id
                row.heartbeat_at = datetime.now()
                await session.commit()
            return row.to_dict()

    async def finish(
        self,
        job_id: str,
        lease_id: str,
        *,
        ok: bool,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
        snapshot_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> dict:
        """收尾：完成一个 generation。还有未跑的 generation 就回 queued。

        `snapshot_id` / `run_id` 由执行方回传并写回 job：job 详情、报告入口都靠这两个
        指针找快照与账本；不回写时 job 行永远是 NULL（run 表里有、job 上没有）。
        """
        now = datetime.now()
        async with self._session_cm() as session:
            repo = ReviewJobRepository(session)
            row = await repo.get_by_id_shared(job_id)
            if row is None:
                raise ResourceNotFoundError(message=f"job 不存在: {job_id}", details={"job_id": job_id})
            assert_fence(
                job_status=row.status, job_lease=row.lease_id, presented_lease=lease_id, job_id=job_id,
            )
            if ok:
                row.processed_generation = (row.processed_generation or 0) + 1
                target = next_status_after_finish(row.requested_generation or 1, row.processed_generation)
                assert_transition(row.status, target, job_id=job_id)
                row.status = target
                row.lease_id = None
                row.error_code = None
                row.error_message = None
                if snapshot_id:
                    row.snapshot_id = snapshot_id
                if run_id:
                    row.run_id = run_id
                if target == STATUS_SUCCEEDED:
                    row.finished_at = now
                else:
                    # 新一轮 generation：有人在这个 job 跑的时候又点了「跑一次」。
                    # 旧快照的观测已经占满 (snapshot, input, path, ordinal) 唯一索引，
                    # 复用它既跑不出新结论也表达不了「文档可能已经变了」，
                    # 所以清空冻结指针，让下一轮重新捕获。
                    row.stage = ""
                    row.snapshot_id = None
                    row.run_id = None
            else:
                # 阶段抛错：先看 attempts 预算。还有预算就回 queued，**stage 不清** ——
                # 重试按它从失败的那一段续跑，已冻结的快照/分类/计划不再重做。
                if should_retry(row.attempts or 0, row.max_attempts or DEFAULT_MAX_ATTEMPTS):
                    assert_transition(row.status, STATUS_QUEUED, job_id=job_id)
                    row.status = STATUS_QUEUED
                else:
                    assert_transition(row.status, STATUS_FAILED, job_id=job_id)
                    row.status = STATUS_FAILED
                    row.finished_at = now
                row.lease_id = None
                row.error_code = error_code or "worker_failed"
                row.error_message = error_message
            # 批次状态跟着 job 走：否则前端会看到「任务 succeeded，批次还 idle」。
            batch = await BatchRepository(session).get_by_id_shared(row.batch_id)
            if batch is not None:
                if row.status == STATUS_SUCCEEDED:
                    batch.status = "succeeded"
                elif row.status == STATUS_FAILED:
                    batch.status = "failed"
                elif row.status == STATUS_QUEUED:
                    batch.status = "queued"
            await session.commit()
            return row.to_dict()

    async def reclaim_stale(self) -> list[str]:
        async with self._session_cm() as session:
            ids = list(await ReviewJobRepository(session).reclaim_stale(datetime.now(), self._lease_ttl))
            await session.commit()
            return ids
