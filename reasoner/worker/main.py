"""worker 进程入口：`python -m reasoner.worker.main`。"""
from __future__ import annotations

import asyncio
import logging
import time

from ..config import (
    ReasonerSettings,
    create_artifact_repository,
    create_registry,
    create_repository,
    create_store,
)
from ..gc import collect_garbage
from .healthcheck import write_heartbeat
from .loop import WorkerLoop

logger = logging.getLogger(__name__)


def build_worker(settings: ReasonerSettings) -> WorkerLoop:
    return WorkerLoop(
        repository=create_repository(settings),
        store=create_store(settings),
        registry=create_registry(settings),
        settings=settings,
        artifact_repository=create_artifact_repository(settings),
    )


async def run_forever(worker: WorkerLoop, settings: ReasonerSettings) -> None:
    logger.info(
        "reasoner-worker 启动: repo=%s storage=%s once=%s",
        settings.job_repo,
        settings.storage_backend,
        settings.worker_once,
    )
    next_gc = 0.0
    while True:
        now = time.monotonic()
        if now >= next_gc:
            try:
                await collect_garbage(
                    worker.store,
                    worker.repository,
                    settings,
                    artifact_repository=worker.artifact_repository,
                )
            except Exception:  # noqa: BLE001 - GC 失败不能拖垮 worker
                logger.exception("reasoner GC 失败")
            next_gc = now + float(settings.gc_interval_seconds)
        worked = await worker.run_once()
        write_heartbeat(settings.worker_heartbeat_file)
        if settings.worker_once:
            return
        if not worked:
            await asyncio.sleep(settings.worker_poll_interval_seconds)


def main() -> None:
    settings = ReasonerSettings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    worker = build_worker(settings)
    try:
        asyncio.run(run_forever(worker, settings))
    except KeyboardInterrupt:  # pragma: no cover - 容器停止
        logger.info("reasoner-worker 收到中断，退出")


if __name__ == "__main__":  # pragma: no cover - 容器入口
    main()
