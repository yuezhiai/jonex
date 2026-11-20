# jonex_core/capability/atomic/ontology_compile/worker.py
# -*- coding: utf-8 -*-
"""[jonex] 编译任务 worker（P2）：轮询 PG 取 queued → 跑编译 → 落终态。

**为什么轮询而非内存队列**：设计 §4.6 要求「服务重启：queued/processing 任务可续跑」，
轮询 PG 天然满足；内存队列则要在进程外再维护一份镜像。

**「待跑」状态用 `queued` 而非 `pending`**：`TaskStatus` 枚举只有
`CREATED/QUEUED/PROCESSING/COMPLETED/FAILED/CANCELLED`（值对齐 raganything，逐字不动），
`pending` 在阶段 1 的模型里**不存在**——按新枚举值实现会需要改枚举，故统一取 `QUEUED`。

**孤儿复位**：worker 崩溃时任务停在 `processing`，下次启动必须能拾起 —— 用
`updated_at` 超时判据（`stale_after_seconds`）区分「崩溃遗留」与「别的 worker 正在跑」。

**chunk 自取**（设计 §4.5 第 ① 步）：调用方没随任务带 `chunks` 时，由本 worker 在**执行时**
经 `chunk_source.fetch_chunks` 自取（见 `_ensure_engine_chunks`）。放在这里而非
`service.run_ontology_only` / `capability._compile` 的理由见该方法自己的 docstring。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from .chunk_source import fetch_chunks
from .deps import build_deps
from .service import run_ontology_only
from .task_model import STATUS_COMPLETED, TaskStatus

logger = logging.getLogger(__name__)


class CompileWorker:
    """编译任务 worker。`run_once()` 供测试同步驱动；`start()/stop()` 供容器常驻。"""

    def __init__(self, store, *, concurrency: int = 2, poll_interval: float = 2.0,
                 stale_after_seconds: int = 1800) -> None:
        self._store = store
        self._concurrency = max(1, int(concurrency))
        self._poll_interval = float(poll_interval)
        self._stale_after = int(stale_after_seconds)
        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()

    # ── 生命周期 ──────────────────────────────────────────────
    async def start(self) -> None:
        await self._reset_stale()
        self._stopping.clear()
        for i in range(self._concurrency):
            self._tasks.append(asyncio.create_task(self._loop(i), name=f"oc-worker-{i}"))
        logger.info("compile worker 已启动 concurrency=%d poll=%ss", self._concurrency, self._poll_interval)

    async def stop(self) -> None:
        self._stopping.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("compile worker 已停止")

    # ── 主循环 ────────────────────────────────────────────────
    async def _loop(self, idx: int) -> None:
        while not self._stopping.is_set():
            try:
                n = await self.run_once()
            except Exception:  # noqa: BLE001 — 循环不能因单轮异常退出
                logger.exception("compile worker #%d 轮询异常", idx)
                n = 0
            if n == 0:
                try:
                    await asyncio.wait_for(self._stopping.wait(), timeout=self._poll_interval)
                except asyncio.TimeoutError:
                    pass

    async def run_once(self) -> int:
        """**原子认领**一条待跑任务并跑完。返回处理条数（0 表示这轮没活）。"""
        task = await self._store.claim_one(TaskStatus.QUEUED.value)
        if task is None:
            return 0

        deps = None
        try:
            deps = build_deps(task_store=self._store)
            # 设计 §4.5 第 ① 步：执行时补齐 chunk（调用方没带时自取）——
            # **必须在 run_ontology_only 之前**：service.py 的前置段只在
            # `if engine_chunks:` 为真时才灌库，缺了就整段静默跳过。
            await self._ensure_engine_chunks(task)
            cancel_event = asyncio.Event()
            await run_ontology_only(deps, task, cancel_event)
            task.status = STATUS_COMPLETED
            task.progress = 1.0
            task.current_step = "done"
        except Exception as exc:  # noqa: BLE001 — 失败必须落终态，不能只打日志
            task.status = TaskStatus.FAILED
            task.ontology_status = "failed"
            task.ontology_error = str(exc)[:500]
            logger.error("compile 任务失败 task=%s: %s", task.task_id, exc)
        finally:
            # 嵌套 try/finally：save 抛错也必须 aclose（否则每任务漏一个连接池）
            try:
                task.updated_at = datetime.now(timezone.utc)
                task.completed_at = task.updated_at
                await self._store.save(task)
            finally:
                if deps is not None:
                    await deps.aclose()
        return 1

    # ── chunk 自取（设计 §4.5 第 ① 步）───────────────────────
    async def _ensure_engine_chunks(self, task) -> None:
        """调用方没随任务带 `chunks` 时**自取全量**并注入任务（就地改 `task.engine_chunks`）。

        为什么落在这里（三个理由，缺一都会错）：

        1. **只有执行时才拿得到**：`engine_chunks` **不是** `task_store._COLUMNS` 里的列
           （见 `task_store.py` 的列白名单注释）—— `capability._compile` 存进任务的那个
           `engine_chunks` 在 `save()` 时被静默丢掉，worker 的 `claim_one` 是**从 PG 行重建**
           任务对象的。故在 `_compile`（建任务）时取 chunk 也到不了执行点，唯一可行的位置
           就是这里。
        2. **失败语义**：本类只被容器入口 `capability.py` 使用（rag 链走的是
           `Reference/Rag-anything/raganything/service/task_manager.py` 里的薄壳 +
           `TaskManager._compile_deps()`，不经本类）。取数失败或取回空一律**向上抛**，
           由 `run_once` 的 `except` 落 `status=failed` + `ontology_error`（可读、经
           `get_compile_status` 回给 KB 对账）—— 绝不静默以零 chunk 继续编译。
           （`ingest_engine_chunks` 自己也会对空 chunks raise，但 `service.py` 用
           `if engine_chunks:` 挡在前面，空列表**根本到不了**那个 raise —— 所以空判据
           必须在这里，不能指望它。）
        3. **结构上不污染 rag 链**：`service.run_ontology_only` 是**两条链共用**的
           （raganything `task_manager.py:91` import 同一个函数，注入宿主 deps）。缺省自取若写进
           那里，rag 链（task 本就没有 jxa chunk）会去 jxa 取数 —— 那正是
           `test_run_ontology_only_rag_chain_skips_ingest` 钉住的行为。放在容器专属的 worker
           里，rag 链的行为**不可能**被改到。

        `mode=extract_only`（rag 链过渡期）**不自取**：设计 §4.5 ①-② 写明「② mode=ingest_extract
        时灌库（**extract_only 跳过本步**）—— LightRAG 已有该文档 chunk，无需灌」。extract_only
        的 chunk 由抽取阶段按 `document_id` 从 LightRAG 直接读，jxa 里**没有**这份文档的 chunk，
        自取必然空/报错 —— 那会把设计 §4.5 明确支持的 extract_only 容器路径打成硬失败。
        """
        if list(getattr(task, "engine_chunks", None) or []):
            # 过渡兼容：调用方带了 chunks 就优先用之（携带通道 P4 后删除）
            return
        mode = str((getattr(task, "config_snapshot", None) or {}).get("mode") or "ingest_extract")
        if mode == "extract_only":
            logger.info(
                "chunk 自取跳过（mode=extract_only，设计 §4.5：chunk 取自 LightRAG）doc=%s",
                task.document_id,
            )
            return
        chunks = await fetch_chunks(
            document_id=task.document_id or "",
            knowledge_base_id=task.kb_id or "",
            tenant_id=task.tenant_id or "",
        )
        if not chunks:
            raise RuntimeError(
                "[jonex][A18] chunk 自取返回空，拒绝以零 chunk 编译（读空正是 A18 锚校验要防的）: "
                f"doc={task.document_id!r} tenant={task.tenant_id!r} kb={task.kb_id!r}"
            )
        task.engine_chunks = chunks
        logger.info("chunk 自取成功并注入任务 doc=%s count=%d", task.document_id, len(chunks))

    # ── 孤儿复位 ──────────────────────────────────────────────
    async def _reset_stale(self) -> None:
        rows = await self._store.list_by_status(TaskStatus.PROCESSING.value, limit=200)
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=self._stale_after)
        for t in rows:
            updated = t.updated_at
            if updated is not None and updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            if updated is None or updated < cutoff:
                t.status = TaskStatus.QUEUED
                t.updated_at = datetime.now(timezone.utc)
                await self._store.save(t)
                logger.warning("复位陈旧 processing 任务 task=%s", t.task_id)
