"""审查 worker 循环：claim → 按 stage 续跑 execute → finish（执行计划 §3.2、§9 R7）。

单进程内一个循环，不引 Celery / Redis 队列：并发上限由「一批次一个 active job」保证。
`run_once()` 是纯编排，可用假 queue / execution 单测。

续跑起点由 `job.stage` 决定：阶段现在是 job 上的真实状态，不再只是一列进度。
被回收或失败重试的 job 从**最后进入过的那一段**起跑 —— 已到 planning 的 job
不会再调 capture，否则同一批次会冻出第二份快照。
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import uuid
from typing import Any, Optional

from jonex_core.common import get_logger

from .job_state import resume_stage

logger = get_logger("logic_engine.worker")

WORKER_ENABLED_ENV = "LOGIC_WORKER_ENABLED"
WORKER_INTERVAL_ENV = "LOGIC_WORKER_INTERVAL_SECONDS"
MAINTENANCE_INTERVAL_ENV = "LOGIC_MAINTENANCE_INTERVAL_SECONDS"


def worker_enabled() -> bool:
    return str(os.getenv(WORKER_ENABLED_ENV, "false")).strip().lower() in ("1", "true", "yes", "on")


def worker_interval() -> float:
    try:
        return max(1.0, float(os.getenv(WORKER_INTERVAL_ENV, "5")))
    except ValueError:
        return 5.0


def maintenance_interval() -> float:
    """维护任务间隔（秒）。<=0 表示关闭（测试与特殊部署用）。"""
    try:
        return float(os.getenv(MAINTENANCE_INTERVAL_ENV, "300"))
    except ValueError:
        return 300.0


class ReviewWorkerLoop:
    """把队列里的 job 跑完的后台循环。"""

    def __init__(
        self,
        *,
        queue: Optional[Any] = None,
        execution: Optional[Any] = None,
        interval: Optional[float] = None,
        worker_id: Optional[str] = None,
    ) -> None:
        self._queue = queue
        self._execution = execution
        self._interval = interval or worker_interval()
        self._worker_id = worker_id or f"logic-worker-{uuid.uuid4().hex[:8]}"
        # 集成测试用真实库：常驻 worker 不能抢测试租户的 job，否则用例里 claim_next
        # 会随机拿到 None。默认让出 tenant_logic_ 前缀，可用环境变量覆盖（逗号分隔）
        prefixes = (os.getenv("LOGIC_WORKER_SKIP_TENANT_PREFIXES", "") or "").strip()
        self._skip_tenant_prefixes = tuple(
            item.strip() for item in prefixes.split(",") if item.strip()
        )
        self._task: Optional[asyncio.Task] = None
        self._stopping = False

    def _services(self):
        if self._queue is None:
            from .services.review_queue_service import ReviewQueueService

            self._queue = ReviewQueueService()
        if self._execution is None:
            from .services.capture_service import ReviewCaptureService
            from .services.review_execution_service import ReviewExecutionService

            self._execution = ReviewExecutionService(
                capture=ReviewCaptureService(), queue=self._queue,
            )
        return self._queue, self._execution

    async def _keep_alive(self, job_id: str, lease_id: str, stop: asyncio.Event) -> None:
        """执行期间持续续约。

        真跑暴露过：语义档逐份文档调 LLM，总耗时超过租约 TTL，而 execute 期间没有心跳，
        job 被判 lease_expired 后回收重试 —— 慢文档（大 PDF / 多图 / VLM）一定会撞上。
        """
        interval = max(1.0, min(self._interval, 10.0))
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=interval)
                return
            except asyncio.TimeoutError:
                try:
                    await self._queue.heartbeat(job_id, lease_id)
                except Exception:
                    # 续约失败不在这里判死：让 execute 自己跑完，finish 会按围栏给出真实结论
                    logger.warning("续约失败: %s", job_id)

    async def run_once(self) -> Optional[dict]:
        """领一个 job 跑完。没有可领的返回 None；出错记 failed 并把 job 交回队列。"""
        queue, execution = self._services()
        job = await queue.claim_next(
            self._worker_id, skip_tenant_prefixes=self._skip_tenant_prefixes,
        )
        if not job:
            return None
        job_id = job.get("id")
        lease_id = job.get("lease_id")
        # 续跑起点：job.stage 是「最后进入过的阶段」，没有记录才从捕获开始
        start_stage = resume_stage(job.get("stage"))
        try:
            stop = asyncio.Event()
            keep_alive = asyncio.create_task(self._keep_alive(job_id, lease_id, stop))
            try:
                result = await execution.execute(job_id, lease_id, start_stage=start_stage)
            finally:
                stop.set()
                keep_alive.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await keep_alive
            await queue.finish(
                job_id, lease_id,
                ok=bool(result.get("executed")),
                snapshot_id=result.get("snapshot_id"),
                run_id=(result.get("run") or {}).get("id"),
            )
            return {
                "job_id": job_id,
                "start_stage": start_stage,
                "executed": bool(result.get("executed")),
                "overall": result.get("overall"),
            }
        except Exception as exc:  # 单 job 失败不能拖垮循环
            logger.exception("审查 job 执行失败: %s", job_id)
            try:
                await queue.finish(
                    job_id, lease_id, ok=False,
                    error_code="worker_exception", error_message=str(exc)[:500],
                )
            except Exception:
                logger.exception("标记 job 失败时又出错: %s", job_id)
            return {"job_id": job_id, "executed": False, "error": str(exc)[:200]}

    async def run_maintenance(self) -> dict:
        """周期维护：保留期清理 + 回收僵死 job（租约过期且重试用尽之外的那些）。

        为什么挂在 worker 里而不是另起调度进程：这两件事都不需要精确时刻，
        跟着已有的循环跑能少一个进程、少一处部署配置。
        """
        queue, _execution = self._services()
        summary: dict = {"reclaimed": 0, "retention": None}
        try:
            reclaimed = await queue.reclaim_stale()
            summary["reclaimed"] = len(reclaimed or [])
        except Exception:
            logger.exception("回收僵死 job 失败")
        try:
            from .services.retention_service import SnapshotRetentionService

            summary["retention"] = await SnapshotRetentionService().apply(operator="worker-scheduler")
        except Exception:
            logger.exception("保留期清理失败")
        try:
            # 规制的「重抽取中」挂在进程内 task 上：服务重启就没了，状态会永久停在 running。
            # 触发侧有 10 分钟自愈阈值，这里再兜一层：把超时的直接标 failed 并写原因，
            # 让界面能显示"中断"而不是一直转圈。
            from .services.config_service import recover_stale_re_extracts

            summary["re_extract_recovered"] = await recover_stale_re_extracts()
        except Exception:
            logger.exception("回收僵尸重抽取失败")
        return summary

    async def _loop(self) -> None:
        logger.info(
            "审查 worker 启动: id=%s interval=%.1fs maintenance=%.0fs",
            self._worker_id, self._interval, maintenance_interval(),
        )
        last_maintenance = 0.0
        while not self._stopping:
            try:
                result = await self.run_once()
                if result:
                    logger.info("审查 job 完成: %s", result)
            except Exception:
                logger.exception("worker 循环异常（继续）")

            interval = maintenance_interval()
            now = asyncio.get_event_loop().time()
            if interval > 0 and now - last_maintenance >= interval:
                last_maintenance = now
                try:
                    summary = await self.run_maintenance()
                    logger.info("维护任务完成: %s", summary)
                except Exception:
                    logger.exception("维护任务异常（继续）")
            await asyncio.sleep(self._interval)

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stopping = False
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stopping = True
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None
