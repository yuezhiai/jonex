"""开放 API operation 过期凭据物理清理调度器（闹钟）。

``ecosystem_management.open_api_operations`` 统一保留 30 天（``expires_at`` 在创建时写入）。
本模块按固定间隔调用 ``OpenApiOperationRepository.delete_expired(now)`` 物理删除
过期行，避免只靠查询侧 404 兜底导致表无限增长。

形状对齐 ``audit_retention_scheduler``：

- 公开 ``run_once()`` 供单测直接调用，不必等定时器；
- 构造器把 ``interval`` / ``session_factory`` / ``repository_factory`` 做成注入口，
  单测不依赖真实 DB；
- ``start()`` 幂等、``stop()`` 未启动也安全、``is_running`` 只读运行态；
- ``_loop`` **首轮立即跑**，一轮异常只记 warning，不退出循环；
- ``interval <= 0`` = 显式关闭（不启动后台任务）。

单副本假设：清理按 ``expires_at < now`` 幂等，多副本并发不会误删，只放大 WAL。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, AsyncContextManager, Callable, Optional

from jonex_core.common.config import get_config
from jonex_core.common.database import get_db_session

logger = logging.getLogger(__name__)


class OpenApiOperationRetentionScheduler:
    """开放 API operation 过期清理后台循环。"""

    def __init__(
        self,
        *,
        interval: Optional[float] = None,
        session_factory: Optional[Callable[[], AsyncContextManager[Any]]] = None,
        repository_factory: Optional[Callable[[Any], Any]] = None,
        now_fn: Optional[Callable[[], datetime]] = None,
    ) -> None:
        config = get_config()
        self._interval = float(
            interval
            if interval is not None
            else config.OPEN_API_OPERATION_RETENTION_INTERVAL_SECONDS
        )
        self._session_factory = session_factory or get_db_session
        self._repository_factory = repository_factory or self._default_factory
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._task: Optional[asyncio.Task] = None

    @staticmethod
    def _default_factory(session: Any) -> Any:
        from ..repository.open_api_key_repository import OpenApiOperationRepository

        return OpenApiOperationRepository(session)

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> bool:
        if self._interval <= 0:
            logger.info(
                "[OpenApiOperationRetention] 调度器已关闭"
                "（OPEN_API_OPERATION_RETENTION_INTERVAL_SECONDS<=0）"
            )
            return False
        if self.is_running:
            return True
        self._task = asyncio.create_task(self._loop())
        logger.info(
            "[OpenApiOperationRetention] operation 过期清理调度器已启动（间隔 %.1fs）",
            self._interval,
        )
        return True

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
            logger.info("[OpenApiOperationRetention] operation 过期清理调度器已停止")

    async def _loop(self) -> None:
        first_run = True
        while True:
            try:
                if not first_run:
                    await asyncio.sleep(self._interval)
                first_run = False
                deleted = await self.run_once()
                if deleted > 0:
                    logger.info(
                        "[OpenApiOperationRetention] 本轮删除 %d 条过期 operation",
                        deleted,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:  # 一轮失败不该让循环死掉
                logger.warning(
                    "[OpenApiOperationRetention] 本轮清理出错，跳过本轮",
                    exc_info=True,
                )

    async def run_once(self) -> int:
        """跑一轮清理，返回删除行数。"""
        cutoff = self._now_fn()
        async with self._session_factory() as session:
            repository = self._repository_factory(session)
            deleted = await repository.delete_expired(cutoff)
        return int(deleted or 0)


# ============================================================
# 进程内单例（能力模块 initialize / shutdown 时用）
# ============================================================

_scheduler: Optional[OpenApiOperationRetentionScheduler] = None


def get_scheduler() -> OpenApiOperationRetentionScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = OpenApiOperationRetentionScheduler()
    return _scheduler


async def start_scheduler() -> Optional[OpenApiOperationRetentionScheduler]:
    scheduler = get_scheduler()
    return scheduler if await scheduler.start() else None


async def stop_scheduler() -> None:
    global _scheduler
    if _scheduler is None:
        return
    await _scheduler.stop()
    _scheduler = None


__all__ = [
    "OpenApiOperationRetentionScheduler",
    "get_scheduler",
    "start_scheduler",
    "stop_scheduler",
]
