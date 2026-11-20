#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""处理任务事件埋点落库（解析 / 抽取 / 编译三阶段）。

与 `search_event_repository.py` 的分工：
- 检索线（请求/步骤/命中/采用）的事件由 `services/search_event_writer.py` 组装；
- **处理线只有本模块**，没有对应的 service 层转发 —— 5 个接线点全部直接调用
  下面的 `record_processing_task`。不在 service 层再套一层同名转发：那是没有
  任何调用者的死代码，只会让「埋点写在哪」多出一个需要同步的副本。

⚠️ **事务纪律（最容易写错的一处）**：`session` 是**必填的第一个形参**，必须复用
调用方当前已有的 session —— 这 5 个落点全都跑在别人已经开着的事务里。在这里
`async with get_db_session()` 另开一个 session 会与外层事务争同一行锁 → 死锁，
或把外层的未提交更新读成旧值 → 丢更新。

埋点失败**绝不影响主流程**：内部吞掉全部异常，但必须留日志（否则永久静默）。
"""

import logging

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.document import DocStatus, OntologyStatus
from ..models.search_event import ProcessingTaskEvent
from .search_event_repository import SearchEventRepository

logger = logging.getLogger(__name__)

# ── task_type 取值（与前端 DoStage / i18n dataOperations.stage.* 一一对应）──
TASK_TYPE_PARSE = "parse"
TASK_TYPE_EXTRACT = "extract"
TASK_TYPE_COMPILE = "compile"

# ── 通用状态取值（事件表 status 列）──
TASK_STATUS_RUNNING = "running"
TASK_STATUS_SUCCESS = "success"
TASK_STATUS_FAILED = "failed"

# error 列截断宽度：与既有编译错误落库口径一致（openkb_service / reconciliation_service
# 都是 error[:1000]），不要在这里另立一套。
_ERROR_MAX_LEN = 1000

# ── 状态映射表（源状态 → 事件表 status）──
# 只映射「处理中 / 终态」，其余源状态（pending / deleting / deleted 等）**不落事件**：
# pending 是「排队待处理」而不是「处理已开始」，落 running 会产生永久僵尸行
# （后续没有对应终态来收它，而 running 会被 pipeline_task_stats.running 永远算进去）。
PARSE_STATUS_MAP = {
    DocStatus.PARSING.value: TASK_STATUS_RUNNING,
    DocStatus.READY.value: TASK_STATUS_SUCCESS,
    DocStatus.FAILED.value: TASK_STATUS_FAILED,
}
EXTRACT_STATUS_MAP = {
    OntologyStatus.EXTRACTING.value: TASK_STATUS_RUNNING,
    OntologyStatus.READY.value: TASK_STATUS_SUCCESS,
    OntologyStatus.FAILED.value: TASK_STATUS_FAILED,
}
# 编译状态是裸字符串列（llm_wiki_compile_status，无 Enum）：
# 只能是 compiling / compiled / failed 三档参与任务；
# **`stale` 不进表** —— 它是 reparse 打的「待重编」标记、不是终态，
# 落成 failed 是错的，落成 running 则没有终态来收（变僵尸）。
COMPILE_STATUS_MAP = {
    "compiling": TASK_STATUS_RUNNING,
    "compiled": TASK_STATUS_SUCCESS,
    "failed": TASK_STATUS_FAILED,
}


def build_processing_task_id(asset_id: str, task_type: str, content_generation: int | None) -> str:
    """确定性组合键 `{asset_id}:{task_type}:{content_generation}`。

    不用 RAG / 编译任务 id：那几个可空（提交前就失败时根本没有）、reparse 会换，
    且解析与抽取可能共用同一个 `rag_task_id` —— 拿它做幂等键会互相覆盖。
    `content_generation` 是 reparse 代次，天然区分「同一资产的第 n 轮处理」，
    且它正是 `claim_ontology_for_retry` 的 CAS 条件之一，语义一致。

    长度：64 + 1 + 7 + 1 + ≤4 ≈ 77 ≤ VARCHAR(128) ✔
    """
    return f"{asset_id}:{task_type}:{int(content_generation or 0)}"


async def record_processing_task(
    session: AsyncSession,
    tenant_id: str,
    *,
    asset_id: str,
    task_type: str,
    status: str,
    doc_id: str | None = None,
    kb_id: str | None = None,
    content_generation: int | None = 0,
    error: str | None = None,
    started_at=None,
    finished_at=None,
) -> bool:
    """写一行处理任务事件（同一 processing_task_id 幂等 upsert）。

    返回 True = 已写；False = 被门禁挡下 / 写入失败（调用方不需要关心，
    埋点成败不影响主流程）。

    时间戳口径：**不传时一律让 DB 用 `func.now()` 填**，不在 Python 侧
    `datetime.now()` —— `processing_task_event.started_at/finished_at` 是
    `TIMESTAMPTZ`，而 asyncpg 对 naive datetime 按 **UTC** 编码，本地（+08）
    naive 值写进去会差 8 小时。让 DB 时钟说话与其余事件列（`received_at` 等
    全部默认 `NOW()`）口径一致。回填脚本要覆盖历史时刻时才显式传值。
    """
    # 门禁：缺租户 / 缺资产 / 缺阶段一律不写（绝不落脏行）
    if not tenant_id or not asset_id or not task_type:
        logger.warning(
            "[jonex] 处理任务埋点缺关键字段，已跳过：tenant=%r asset=%r task_type=%r",
            tenant_id, asset_id, task_type,
        )
        return False

    try:
        if status == TASK_STATUS_RUNNING:
            # 开工：带 started_at，且**显式清空** finished_at / error ——
            # 同一 processing_task_id 可能被重跑（reparse 走的是新代次，但
            # 同一代次内重复进入处理中的情形仍要保证不会残留上一轮终态）。
            _started = started_at if started_at is not None else func.now()
            _finished = None
            _error = None
        elif status in (TASK_STATUS_SUCCESS, TASK_STATUS_FAILED):
            # 收工：started_at 不传（仓储层用 coalesce 保住第一次写的开工时间）
            _started = started_at
            _finished = finished_at if finished_at is not None else func.now()
            _error = (error or None)
            if _error is not None:
                _error = _error[:_ERROR_MAX_LEN]
        else:
            logger.warning(
                "[jonex] 处理任务埋点收到非法 status=%r，已跳过（task_type=%s asset=%s）",
                status, task_type, asset_id,
            )
            return False

        repo = SearchEventRepository(session)
        await repo.upsert_processing_task_event(
            tenant_id,
            processing_task_id=build_processing_task_id(
                doc_id or asset_id, task_type, content_generation
            ),
            asset_id=asset_id,
            task_type=task_type,
            status=status,
            error=_error,
            started_at=_started,
            finished_at=_finished,
            kb_id=kb_id,
        )
        return True
    except Exception:  # noqa: BLE001 — 埋点失败不得影响主流程，但必须留日志
        logger.warning(
            "[jonex] 处理任务埋点写入失败（不影响主流程）：asset=%s task_type=%s status=%s",
            asset_id, task_type, status, exc_info=True,
        )
        return False


async def record_compile_task(
    session: AsyncSession,
    tenant_id: str,
    *,
    document_id: str,
    compile_status: str,
    kb_id: str | None = None,
    content_generation: int | None = 0,
    error: str | None = None,
) -> bool:
    """编译状态（`llm_wiki_compile_status` 的裸字符串）→ 事件行的薄封装。

    三个回写点（`openkb_service._record_openkb_status`、
    `reconciliation_service._record_openkb_status` / `_record_openkb_status_by_id`）
    的映射口径只住这里一处：

    - `compiling/compiled/failed` → running/success/failed；
    - **`stale` 一律不落事件** —— 它是 reparse 打的「待重编」标记、不是终态。
      落 failed 是错的（它没失败）；落 running 则没有终态来收它，会变成
      `pipeline_task_stats.running` 里永远清不掉的僵尸行。

    `error` 只在 failed 档传给事件行（success 带一段旧错误会误导排障）。
    """
    task_status = COMPILE_STATUS_MAP.get(compile_status)
    if not task_status:
        return False
    return await record_processing_task(
        session, tenant_id,
        asset_id=document_id, task_type=TASK_TYPE_COMPILE, status=task_status,
        doc_id=document_id, kb_id=kb_id, content_generation=content_generation,
        error=error if task_status == TASK_STATUS_FAILED else None,
    )


async def jxa_reparse_is_safe(
    session: AsyncSession, tenant_id: str, document_id: str
) -> bool:
    """该 jxa 文档重新解析是否安全 —— 即 **LightRAG 里没有它的内容**。

    ── 为什么需要它 ──

    jxa 链的 compile 步会把引擎全量 chunk 推进 LightRAG
    （`task_manager._ingest_engine_chunks`），但**全程没有删除**：五步是
    「锚校验 → 表格存档 → 逐条 upload_text → 轨道等待 → 读回校验」。而 jxa 文档的
    `rag_doc_ids` 恒为 `[]`（它在 compile 步才推、不在 parse 步），所以 rag 链那套
    `old_rag_doc_ids` 全量替换机制在 jxa 链上**拿不到可删的 id**。

    ⇒ 对**已编译过**的 jxa 文档做重新解析，旧 chunk 会以孤儿的形态留在 LightRAG 里
    （检索仍命中、锚指向已不存在的 chunk ⇒ 引用打不开），且**不报错**。
    故重新解析只对「确定没东西」的文档开放。

    ── 判据：**该文档从未有过任何 `extract` 事件** ──

    事件表是**追加的**（不是当前值），`task_type='extract'` 由
    `document_repository.set_ontology_status` 在 `ontology_status` 每次离开
    `PENDING` 时写入（`EXTRACT_STATUS_MAP`：EXTRACTING/READY/FAILED →
    running/success/failed；`PENDING` 不在表里 ⇒ 不落事件）。所以「零条 extract
    事件」等价于「`ontology_status` 从未离开 `PENDING`」 ⇒ **parse 都从未成功收尾过**
    ⇒ LightRAG 里必然没东西。
    （⚠️ 别被名字带偏：`set_status` 写的是 **parse** 事件、`set_ontology_status`
    才写 extract —— 判据指向的写入点只有一个。）

    ⚠️ **不要改成 `task_type='compile'`**：那个 task_type 由
    `llm_wiki_compile_status` 驱动，写入点只有 OpenKB / LLM-Wiki 链
    （`openkb_service.py:438`、`reconciliation_service.py:2886/3402`）。
    jxa 链的 compile 步做的是本体抽取，走的就是 `TASK_TYPE_EXTRACT`。
    用 `'compile'` 会对**每一份** jxa 文档都判"安全"⇒ 全部放行 ⇒ 留孤儿。

    ⚠️ **不要按 `status` 过滤**：任何 extract 事件都算"本体活动"。收紧到
    `success` 会把「抽取跑到一半失败」的文档误放行 —— 而那正是"可能已部分推送"
    的高危档（`_ingest_engine_chunks` 是条级重试，失败前的条已经进库了）。

    ⚠️ **保守方向**：parse 成功但 compile 从未跑的文档也会被拒（reconciliation
    收尾那条 `set_ontology_status(READY)` 走默认 `emit_task=True`，写了一条"假"
    extract 事件）。**过保守是安全的**，本期接受。
    """
    if not tenant_id or not document_id:
        # 空值一律按**不安全**处置（保守），且不打库
        return False
    count = (
        await session.execute(
            select(func.count())
            .select_from(ProcessingTaskEvent)
            .where(
                ProcessingTaskEvent.tenant_id == tenant_id,
                ProcessingTaskEvent.asset_id == document_id,
                ProcessingTaskEvent.task_type == TASK_TYPE_EXTRACT,
                ProcessingTaskEvent.is_deleted == 0,
            )
        )
    ).scalar_one()
    return int(count) == 0


__all__ = [
    "COMPILE_STATUS_MAP",
    "EXTRACT_STATUS_MAP",
    "PARSE_STATUS_MAP",
    "TASK_STATUS_FAILED",
    "TASK_STATUS_RUNNING",
    "TASK_STATUS_SUCCESS",
    "TASK_TYPE_COMPILE",
    "TASK_TYPE_EXTRACT",
    "TASK_TYPE_PARSE",
    "build_processing_task_id",
    "jxa_reparse_is_safe",
    "record_compile_task",
    "record_processing_task",
]
