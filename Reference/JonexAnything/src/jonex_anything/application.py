"""进程内门面（spec §5.0 / D1）。

适配器（`jonex_core/capability/atomic/jonex_anything/`）与本地 FastAPI 两个入口
**共用这一个门面** —— 两条路各写一套的话，「本地跑得通、平台上跑不通」会变成常态。

职责边界：门面只做「建任务 → 入队」与「读任务状态」，**不碰**解析链路的任何一步 ——
那些在 `service/orchestrator.py`，由后台 runner 执行。所以这里的方法都是毫秒级返回，
调用方（网关 / Sidecar）不会被分钟级的解析拖住。
"""

from __future__ import annotations

import structlog

from jonex_anything.infra.db import session_scope
from jonex_anything.infra.settings import Settings, get_settings
from jonex_anything.kernel.errors import AppError
from jonex_anything.service.orchestrator import (
    IngestDeps,
    TaskRunner,
    _real_fetch,
    _real_parse,
    _real_parse_audio,
    run_ingest,
)
from jonex_anything.service.tasks import (
    TaskView,
    ensure_task,
    get_task,
    require_scope,
    to_view,
)

logger = structlog.get_logger(__name__)


class JonexAnythingApplication:
    def __init__(
        self, *, settings: Settings | None = None, runner=None, deps: IngestDeps | None = None
    ) -> None:
        self._settings = settings or get_settings()
        self._runner = runner
        # 生产装配写全（真取文件、真解析），不靠 `IngestDeps()` 的默认值：
        # 默认值只是「字段有默认实现」，拿它当生产装配会让「注入点没接上」变成一个
        # 静默的假成功 —— 用例注入假实现走 `deps` 参数。
        #
        # ⚠ 推送出口已于 2026-09-24 随产物边界收缩**整体删除**（引擎只到切片）。
        # 这里**不该**再出现任何 LightRAG 相关装配；要重推请先回到 spec
        # `docs/superpowers/specs/2026-09-24-jonex-anything-chunk-only-scope-design.md` §2「不做」。
        self._deps = deps or IngestDeps(
            fetch=_real_fetch, parse=_real_parse, parse_audio=_real_parse_audio
        )

    async def start(self) -> None:
        if self._runner is None:
            self._runner = TaskRunner(max_concurrency=self._settings.ingest_max_concurrency)
        await self._runner.start()
        logger.info(
            "jonex_anything_started",
            max_concurrency=self._settings.ingest_max_concurrency,
        )

    async def shutdown(self) -> None:
        """停 runner。**不抛** —— 它挂在 FastAPI 的 lifespan 上，抛了会让进程带着
        未关闭的连接退出（`stop()` 已经把「等在跑的任务收敛」也一起做了）。"""
        if self._runner is not None:
            await self._runner.stop()
        logger.info("jonex_anything_stopped")

    async def submit_ingest(
        self,
        *,
        tenant_id: str,
        kb_id: str,
        doc_id: str,
        file_url: str = "",
        file_name: str | None = None,
        preset: str | None = None,
        idempotency_key: str | None = None,
        modality_enrich: bool | None = None,
        deliver_raw_artifact: bool | None = None,
        artifact_kind: str | None = None,
        local_path: str | None = None,
        content_generation: int | None = None,
    ) -> str:
        """建任务 + 立刻返回 task_id；实际执行在后台。

        **必须先 `await start()`**：`self._runner` 是在那里建的。不守卫的话，
        忘了调 start 会在 `self._runner.submit(...)` 上抛 `AttributeError`
        —— 一个 500 形状的失败，而不是「你用错了」。

        **只在新建时入队**（`created`）：同 `idempotency_key` 的第二次调用复用既有行，
        而那一行通常**已经在跑**。无条件入队的话，第二路执行流会把这条正在跑的任务
        打成 `FAILED` 且没有数据，且 `FAILED` 是终态、重试立刻返回 —— 没人清得掉。
        详见 `tasks.ensure_task` 与 `orchestrator.run_ingest`。

        `modality_enrich`（P3b）**只透传**：门面不解释它（`None` = 跟随引擎总闸，
        由后台那一路按 `resolve_modality_enrich` 判），落库时机与「只在新建立即生效」
        的规则都在 `tasks.ensure_task` 里。

        `deliver_raw_artifact`（P3b）**只透传**：`None` = 没指定（与 `False` 行为
        相同，不交付），由后台那一路按任务行上的值判；落库时机同上。

        `artifact_kind` / `local_path`（P4b）同样**只透传**、只在真新建时落库。
        `artifact_kind` 点名产物格式（`content_list` / `content_md`），优先级高于
        旧的布尔；`local_path` 是 local 存储的共享卷路径，**非空时优先于
        `file_url`**。`file_url` 因此可为空（local 文档没有预签名 URL）——
        两者都空时由 `tasks.ensure_task` 抛 `ValidationError`。

        `content_generation`（rev2 §4.4）**只透传、仅溯源**：门面不解释它，
        落库时机与「只在新建立即生效」的规则都在 `tasks.ensure_task` 里。
        """
        if self._runner is None:
            raise AppError("JonexAnythingApplication 未 start()，无法提交摄取任务")

        # 作用域校验只留一份规则（`tasks.require_scope`）：早先在门面里逐字抄过一遍
        require_scope(tenant_id, kb_id, doc_id)

        async with session_scope() as session:
            task, created = await ensure_task(
                session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                file_url=file_url, file_name=file_name, preset=preset,
                idempotency_key=idempotency_key, modality_enrich=modality_enrich,
                deliver_raw_artifact=deliver_raw_artifact,
                artifact_kind=artifact_kind, local_path=local_path,
                content_generation=content_generation,
            )
            task_id, status = task.task_id, task.status

        if not created:
            # 复用：这一行要么**已经在跑**，要么**已有定论** —— 两种都不入队。
            # 要定论的话，KB 走 `get_task_status`（后台那一路跑完会把它写进行里）。
            logger.info("ingest_task_already_running", task_id=task_id, status=status)
            return task_id

        self._runner.submit(
            run_ingest(task_id, deps=self._deps, session_factory=session_scope)
        )
        logger.info("ingest_submitted", task_id=task_id, tenant_id=tenant_id, kb_id=kb_id,
                    doc_id=doc_id)
        return task_id

    async def get_task_status(self, *, task_id: str, tenant_id: str) -> TaskView | None:
        async with session_scope() as session:
            task = await get_task(session, task_id=task_id, tenant_id=tenant_id)
            return None if task is None else to_view(task)
