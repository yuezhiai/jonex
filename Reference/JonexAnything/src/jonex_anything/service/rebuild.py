"""切片编排（spec §5.0 / D12）：读 `parsed_spans` → `build_chunks` → **连 spans 一起重提交**。

**解析质量报告的第二条路径（单元一 DQ-A6）**：本文件与 `service/ingest.py` 是
`build_chunks` 的两处调用点（`:255` 的注释点名这是「两条路径静默漂移」的高危点），
质检**两处都有**。两侧的差别是**输入面**，不是口径：这里从 DB 读 `SpanRecord`，
**没有 `content_list` / `middle_json`** ⇒ `source=None`、切块侧只剩纯 chunks 的那 3 条
（其余 5 条**键缺失** = 不适用，逐条见 `build_quality_report` 的表）。
报告**不落库**（这条路是管理端点、全链没有任务行）——随返回值出去。

**为什么要连 spans 一起重提交**：P1 的 ingest 是单事务全替换且 `chunks` 必填
（P1 rev1.2 的 D13），不存在「只换 chunks」的模式。副作用是 `span_id` 换一批 ——
这是 P1 的**已知限制 #1**（`span_id` 跨重传不稳定、不是业务身份），本阶段明确接受：
跨版本稳定的身份是 `content_index` 与 `reading_order`。

**读之前先取 D12 的 advisory lock**（`rebuild_chunks` 的第一步）：本函数是「读 span →
写投影」的读-改-写，锁若晚到（只在 `replace_projection` 的 DELETE 前才取），一次并发
`/spans:ingest` 提交的新版本会被静默回滚。详见 `rebuild_chunks` 的 docstring。
"""

from __future__ import annotations

from dataclasses import dataclass

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.domain.chunk.chunker import build_chunks
from jonex_anything.domain.chunk.file_source import parse_file_source
from jonex_anything.domain.chunk.models import ChunkStats
from jonex_anything.domain.modality.targets import MODALITY_CTYPES
from jonex_anything.domain.quality.models import QualityReport
from jonex_anything.domain.span.models import MediaKind, SpanDraft, SpanRecord
from jonex_anything.infra.settings import Settings
from jonex_anything.kernel.errors import (
    ConflictError,
    FileSourceParseError,
    ValidationError,
)
from jonex_anything.service.quality_report import build_quality_report
from jonex_anything.service.semantic_scoring import (
    prepare_semantic_provider,
    record_semantic_counters,
    union_with_structural,
)
from jonex_anything.storage.repository import (
    acquire_document_lock,
    fetch_chunks_by_doc,
    fetch_spans_by_doc,
    replace_projection,
)

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class RebuildResult:
    span_count: int
    chunk_count: int
    relation_count: int
    degraded_span_count: int
    stats: ChunkStats
    # 解析质量报告（单元一 DQ-A6）。**不落库**：本路径是 `/chunks:rebuild` 管理端点，
    # 全链**没有任务行** —— 报告随返回值出去（写到「并非产出它的任务行」上是语义上
    # 的谎）。`None` = 质检段炸了（best-effort，不改 rebuild 本身的结论）。
    # ⚠ 已知开口（单元一不处置）：rebuild 之后，ingest 任务行上**存下来**的那份报告
    # 就陈旧了（切块侧指标描述的是旧 chunks）—— 库里那份不会跟着更新。
    quality_report: QualityReport | None


def _require_meaningful_scope(tenant_id: str, kb_id: str, doc_id: str) -> None:
    """作用域三值不得为空（或纯空白）。

    本函数也是**写入路径**（`replace_projection` 恒全替换三张表），而 `/spans:ingest`
    的作用域纪律目前只挂在它的 DTO 上（`api/routers/spans.py` 的
    `_require_meaningful_kb_id` / `_require_meaningful_doc_id`）。`rebuild_chunks` 是
    **第二条写入入口**（**入库链路并不调它**，见 `service/ingest.py` 的模块说明；
    它自己的 DTO 守卫只护 `/chunks:rebuild` 那一条 HTTP 路径）——
    上面那些 DTO 守卫在这里一格也拦不到。

    空串不是「未指定」，而是一个真实存在、谁都不该用到的作用域：放它进来，本函数会
    读到一个空投影、切出 0 个 chunk、再把空投影写回去，返回 200 / 正常的
    `RebuildResult(span_count=0)` —— 坏请求伪装成「这份文档确实没有 span」。
    doc_id 更是投影的 scope key 与 advisory lock 的入参。

    抛 `ValidationError`（400）而非 `ValueError`：本函数会被路由直接 await，
    裸 `ValueError` 在那里是未处理异常 → 500。
    """
    for name, value in (("tenant_id", tenant_id), ("kb_id", kb_id), ("doc_id", doc_id)):
        if not value.strip():
            raise ValidationError(f"{name} 不能为空或纯空白", detail={"field": name})


@dataclass(frozen=True)
class _ModalityEvidence:
    """现有投影里「重建会毁掉什么」的证据（A12 confirm 门，全按该文档动态计数）。

    三个计数彼此独立：`aext_chunks` 是 `asset_chunks` 的子集，`unparsable_chunks`
    是另一类（锚点解不开的行，无法归类、单独触发）。
    """

    asset_chunks: int
    aext_chunks: int
    unparsable_chunks: int

    @property
    def triggers_confirm(self) -> bool:
        """是否要求显式确认才放行重建。

        宽口径的两条触发：存在模态块（`asset_chunks`），或存在坏锚点行
        （`unparsable_chunks`）。**不用 `aext` 当主判据**：`orchestrator.py:246-248`
        明说资产段失败不阻塞富化（富化照跑、`aext` 不写），资产段总闸可关、成本闸
        筛图同理 —— 「无 `aext` 但已被富化」是现实状态，只认 `aext` 必漏。误报面
        （有模态块但确无产物）只多一次确认，与漏检的静默数据损失不对称。
        """
        return self.asset_chunks > 0 or self.unparsable_chunks > 0


async def _scan_existing_modality_evidence(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> _ModalityEvidence:
    """扫描现有 chunk 投影，统计重建的损失面证据（A12 confirm 门）。

    模态块判据走 `MODALITY_CTYPES`（富化闸门，`targets.py`），**不是**
    `chunker.IMAGE_ASSET_CTYPES`（那个管寻址；两处注释都警告「今天同集、语义不同」）。
    坏锚点行（`FileSourceParseError`）跳过解析、单独计数：无法排除它是被改坏的模态行，
    且重建会以重算结果全量覆盖，损失不可评估 ⇒ 由 `triggers_confirm` 一并保守拦下。
    """
    records = await fetch_chunks_by_doc(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    asset_chunks = aext_chunks = unparsable_chunks = 0
    for record in records:
        try:
            params = parse_file_source(record.file_source).params
        except FileSourceParseError:
            unparsable_chunks += 1
            continue
        if params.get("ctype") not in MODALITY_CTYPES:
            continue
        asset_chunks += 1
        if params.get("aext"):
            aext_chunks += 1
    return _ModalityEvidence(asset_chunks, aext_chunks, unparsable_chunks)


def _rebuild_confirm_message(evidence: _ModalityEvidence) -> str:
    """409 提示：给出损失面（动态计数）、后果与解除方式。

    两个分支按**主触发**分：`asset_chunks == 0` 时坏锚点行才是触发者，措辞不能再说
    「这些模态块」——那会指代 0 块（`unparsable_chunks` 单独触发在 `triggers_confirm`
    里是并列条件，但消息叙事必须以实际存在的损失面开头）。
    """
    if evidence.asset_chunks:
        msg = (
            f"该文档现有投影含 {evidence.asset_chunks} 个模态块（image/chart，"
            f"其中 {evidence.aext_chunks} 个带 aext 锚点）。重建会重算这些块的 content 与 "
            "file_source：已完成的 VLM 富化与资产上传产物会被覆盖/抹掉，"
            "且无法通过重跑富化恢复（只能重新入库）。"
        )
        if evidence.unparsable_chunks:
            msg += f"另有 {evidence.unparsable_chunks} 行锚点无法解析，将被重算结果覆盖。"
    else:
        msg = (
            f"该文档现有投影检测到 {evidence.unparsable_chunks} 行锚点无法解析"
            "（无法排除是被改坏的模态行）。重建会以重算结果覆盖这些行，"
            "其中若有已完成的富化/资产产物将无法恢复。"
        )
    return msg + "确认重建请带 confirm=true 重试。"


def spans_to_drafts(records: list[SpanRecord]) -> list[SpanDraft]:
    """把读回的 span 记录还原成可直接回写的 `SpanDraft`（字段一一对应）。"""
    return [
        SpanDraft(
            content_index=r.content_index,
            reading_order=r.reading_order,
            span_type=r.span_type,
            page_idx=r.page_idx,
            bbox=list(r.bbox),
            time_start=r.time_start,
            time_end=r.time_end,
            text=r.text,
            caption=r.caption,
            footnote=r.footnote,
            list_items=r.list_items,
            text_level=r.text_level,
        )
        for r in records
    ]


async def rebuild_chunks(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    media_kind: MediaKind = "document",
    confirm: bool = False,
    settings: Settings | None = None,
) -> RebuildResult:
    """重算一个文档的 chunk 层。调用方负责提交事务（`session_scope` 会提交）。

    **锁必须在读 span 之前取**（D12，P1 引入该锁就是为了这一类 bug）。本函数的
    读-改-写跨越了「读 span」与「`replace_projection` 里的 DELETE」两处，而
    `replace_projection` 只在 DELETE 前才取锁 —— 那样会留下这个交错：

        rebuild 读到 spans v1 → 并发的 `/spans:ingest` 整个提交 v2（它拿锁、写、放锁）
        → rebuild 此刻才拿锁、DELETE 掉 v2、按 v1 算出的 chunks 写回

    后到的 rebuild 把**已经返回 200 的**那次 ingest 静默回滚掉了。把锁提到读之前，
    v2 要么在 rebuild 拿到锁之前就已提交（⇒ rebuild 读到的是 v2，语义正确），要么
    就只能排在 rebuild 之后 —— 两种顺序都不会丢写入。

    `pg_advisory_xact_lock` 可重入，故 `replace_projection` 里那次重复获取是空操作。

    ⚠️ **打分发生在 advisory lock 之内 —— 这是有意的，不要「优化」到锁外。**
    `prepare_semantic_provider` 要走一次网关，于是锁会横跨一次网络调用。取舍：
    锁保护的是「读 span → 写投影」这一段读-改-写（上面的交错就是它防的），
    把打分挪到锁外就得在写回**之前**重新校验 spans 有没有变 —— 那才是真 bug
    （多一次查询还不保证等价）。重切片是低频管理操作，等一次网关调用可以接受。

    ⚠️ **重算会覆盖 P3 写入的 content，并抹掉 `aext` 锚点**：本函数按 `parsed_spans`
    **重新生成**每个 chunk 的 `content` 与 `file_source` —— 而富化（P3）是**原地替换**
    `parsed_chunks.content` 的，资产上传段则往 `file_source` 里补过 `aext`。两者的产物都落在
    **同一批列**上。⇒ 对**已富化**的文档跑一次重建：VLM 生成的 `image` / `chart` 描述会被
    **覆盖回空占位**，`aext` 锚点也会**消失**，且**都不报错**。
    实测（一份 200 页 PDF，306 个 image/chart 块）：空块 `image` 23 → 164、`chart` 0 → 27
    （**共 168 条** VLM 描述被覆盖：`image` 141 + `chart` 27）；带 `aext=` 的锚点 **283 → 0**
    ⇒ 此时 `POST /chunks:enrich`（重跑富化）**也失效**（实测 `skipped_no_aext: 306`、
    `written: 0`）。
    ⇒ **恢复只能重新入库**（走 ingest 管线：投影 → 资产上传 → 富化）。

    **confirm 门（A12）**：取锁后、读 span 前会扫描现有投影（`_ModalityEvidence`，
    判据见 `_scan_existing_modality_evidence`）——发现模态块或坏锚点行时，未带
    `confirm=True` 一律抛 `ConflictError`（409），防的正是上面这段「静默覆盖」。
    带 `confirm=True` 视为调用方已读提示、自担覆盖；无证据时本参数无任何影响。
    """
    _require_meaningful_scope(tenant_id, kb_id, doc_id)
    await acquire_document_lock(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    if not confirm:
        evidence = await _scan_existing_modality_evidence(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
        if evidence.triggers_confirm:
            # 被拦是低频人工操作的信号，值得留痕：事后排查「为什么这次 rebuild 没生效」
            # 时，日志里得有「拦过、拦的是谁、损失面多大」（warning 先例：`spans.py`）。
            logger.warning(
                "chunks_rebuild_blocked",
                tenant_id=tenant_id,
                kb_id=kb_id,
                doc_id=doc_id,
                asset_chunks=evidence.asset_chunks,
                aext_chunks=evidence.aext_chunks,
                unparsable_chunks=evidence.unparsable_chunks,
            )
            raise ConflictError(
                _rebuild_confirm_message(evidence),
                detail={
                    "asset_chunks": evidence.asset_chunks,
                    "aext_chunks": evidence.aext_chunks,
                    "unparsable_chunks": evidence.unparsable_chunks,
                },
            )
    records = await fetch_spans_by_doc(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    # 与 `ingest_projection` **同形**的三行（这是「两条路径静默漂移」的高危点，
    # 故写法逐字一致）。见那里的注释。
    outcome = await prepare_semantic_provider(
        records,
        settings=settings,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
    )
    chunks, stats = build_chunks(
        records,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        media_kind=media_kind,
        provider=union_with_structural(outcome.provider),
    )
    record_semantic_counters(stats, outcome)
    result = await replace_projection(
        session,
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        drafts=spans_to_drafts(records),
        chunks=chunks,
        media_kind=media_kind,
    )
    logger.info(
        "chunks_rebuilt",
        tenant_id=tenant_id,
        kb_id=kb_id,
        doc_id=doc_id,
        media_kind=media_kind,
        span_count=result.span_count,
        chunk_count=result.chunk_count,
        **vars(stats),
    )
    # ── 解析质量报告（第二条路径，与 ingest 共用同一份组装）────────────────
    # **在上面那次投影写回之后**：指标要吃刚算出来的 `chunks` / `stats`。
    # `content_list` / `drafts` / `parsed` **三个都缺**（结构性的：这条路从 DB 读
    # `SpanRecord`，根本没有解析产物）⇒ `source=None`、切块侧只剩纯 chunks 的那 3 条
    # （其余 5 条键缺失，逐条见 `build_quality_report` 的表）。
    # 与 ingest 侧同档 best-effort：**质检炸了不许改 rebuild 的结论**。
    quality_report: QualityReport | None = None
    try:
        quality_report = build_quality_report(
            tenant_id=tenant_id,
            kb_id=kb_id,
            doc_id=doc_id,
            chunks=chunks,
            records=records,
            stats=stats,
            content_list=None,
            drafts=None,
            parsed=None,
            media_kind=media_kind,
        )
    except Exception:  # noqa: BLE001 —— 质检是观测，不许带崩 rebuild（同 ingest 的 D11）
        logger.exception(
            "quality_stage_crashed",
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
        )
    return RebuildResult(
        span_count=result.span_count,
        chunk_count=result.chunk_count,
        relation_count=result.relation_count,
        degraded_span_count=result.degraded_span_count,
        stats=stats,
        quality_report=quality_report,
    )
