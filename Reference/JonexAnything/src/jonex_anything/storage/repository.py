"""Span projection 的读写。

写入是**单事务全替换**（D13），并**按 (tenant_id, kb_id, doc_id) 串行化**（D12）：
并发替换同一文档会互相覆盖 —— 尤其在目标文档「首次写入」（旧行为空、DELETE
不产生行锁）时，唯一约束只会让其中一方报错，而两版 span 数不同时会留下混合版本。
故必须在 DELETE 之前取 document-scoped 的 advisory lock。

写入侧有**两条**通道，共用上面那把锁，但语义相反，不要混用：

- `replace_projection` —— 全替换三张表（P1 ingest / P2 切片）。副作用是换一批
  `span_id`，`chunk_index` 也可能整体重排。
- `update_chunk_contents` —— **原地写回**（spec §5.4，P3 内容富化的唯一入口）。
  恒不增删行、不动 `chunk_index`、不碰 `parsed_chunk_spans`：它保护的是 P2 定稿
  的编号与关系（P2 spec 不变量 13），所以它不能走全替换那条路。
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.domain.chunk.file_source import patch_file_source
from jonex_anything.domain.span.models import MediaKind, SpanDraft, SpanRecord
from jonex_anything.domain.text_sanitize import clean_text, strip_control_chars
from jonex_anything.kernel.errors import FileSourceParseError, ValidationError
from jonex_anything.storage.models import (
    IngestTask,
    ParsedChunk,
    ParsedChunkSpan,
    ParsedSpan,
    require_column_widths,
)

logger = structlog.get_logger(__name__)

_BBOX_MIN, _BBOX_MAX = 0.0, 1000.0

# parsed_chunks.reference_id 是 String(16)：超长同样是 flush 期的 DataError → 500。
_REFERENCE_ID_MAX_LEN = 16

# parsed_spans.span_type 是 String(32)：同样由客户端可控（content_list 的 `type`
# 经 str() 得来），超长同样是 flush 时的 DataError → 500。
_SPAN_TYPE_MAX_LEN = 32

# chunk_index / page_idx 两列是 PostgreSQL integer(int4)：越界值在 flush 时是
# asyncpg 的 DataError（`/spans:batch` 是死在 `IN (...)` 的参数绑定上）→ 500。
_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1

# time_start / time_end 是 Numeric(10, 3)：10 位有效数字、3 位小数 ⇒ 整数部分最多
# 7 位。上界**不是** 1e7：PG 在赋值时按四舍五入取 3 位小数，9999999.9996 会先被
# 舍成 10000000.000 再溢出（numeric field overflow → 500），故放行线是 9999999.9995。
_TIME_ABS_MAX = 9999999.9995


@dataclass(frozen=True)
class SpanRef:
    """一个 chunk 对某个 span 的引用。

    **两套坐标系，别混用**（甲阶段 T5b 引入第二套）：

    - `text_start` / `text_end` —— **`content` 坐标系**：本包 `content` 串里，该 span
      的片段所占的 `[start, end)`。消费方只有四处，全在 `content` 空间：
      `replace_projection` 落库、`validate_inputs` 的范围校验、`update_chunk_contents`
      的契约 7（带偏移的行禁改 `content`）、以及 `evals/metrics.py` 的
      `body_coverage` / `traceability_rate`（由 `evals/run.py::compare` 调用；
      **不渲染锚点** —— `file_source` 的字符偏移锚点键是 `cstart` / `cend`，打包器
      从不传它们）。生产方是 `domain.quality.views.chunk_views`。它的原点是**每包
      各自**的 `body_base`（包头 `【…】\\n` 的长度），故**跨包不可比**。
    - `source_start` / `source_end` —— **源 span 文本坐标系**：本包携带的、属于该
      `reading_order` 的字符，在 `span.text` 内的 `[start, end)`，**含被消费进包头行的
      标题字符**。同一 span 被拆到两个包时，两包各报**它在源里的真实位置**（第二包不
      从 0 起），并集即该 span 被携带的整段。供 `content_coverage`（源侧覆盖率，
      `evals/metrics.py`）使用 —— 这正是它存在的理由：`content` 偏移被包头前缀平移、
      且每包重置，冒充源偏移会把「丢了 91% 的包」算成**覆盖良好**，且不报错。

    **只有文本打包器填第二套**（`domain/chunk/text_packer.py`）。表格行 / 契约占位行
    恒为 `None`（内容归 P3，没有可切片的源文本）。这两列**不落 `parsed_chunk_spans`**
    （表里只有 `text_start` / `text_end`），本字段是**切片层发出的内存契约**，需要落库
    的消费方要先加列；反查读口 `fetch_spans_for_chunks` 返回的是 `SpanRow`，它**没有
    这两个字段** —— 写 `row.source_start` 得到的是 `AttributeError`（「你读错口了」），
    **不是 `None`**（「没填」），两者对排查的含义正好相反。

    **「同时给出或同时为 `None`」是事实陈述，不是被强制的约束**：`text_start` /
    `text_end` 那一对由 `replace_projection` 前的 `validate_inputs` 强制（一有一无即
    `ValidationError`）；`source_start` / `source_end` **没有任何校验点**，靠的是
    **生产者约定** —— 文本打包器是唯一写入方，两端点由 `text_packer._src_span(unit)`
    在同一表达式里成对产出，结构上写不出半对（3 份语料实测半填 0 条）。
    """

    reading_order: int
    text_start: int | None
    text_end: int | None
    source_start: int | None = None
    source_end: int | None = None


@dataclass(frozen=True, kw_only=True)
class ChunkInput:
    """一个 chunk 的写入输入。

    **只能关键字构造**：`content` 与 `file_source` 是相邻的两个 `str`，
    位置传参（如 `ChunkInput(0, "ref", "content", "fs", [])`）会把
    `reference_id`/`content` 静默换位而不报错，`kw_only=True` 让这类误用
    直接变成 TypeError。
    """

    chunk_index: int
    content: str
    file_source: str
    reference_id: str | None = None
    spans: list[SpanRef] = field(default_factory=list)


@dataclass(frozen=True)
class ReplaceResult:
    span_count: int
    chunk_count: int
    relation_count: int
    degraded_span_count: int


def advisory_key(tenant_id: str, kb_id: str, doc_id: str) -> int:
    """由完整作用域派生 64 位有符号整数，供 pg_advisory_xact_lock 使用。

    不同 doc 的 key 碰撞只会造成多余串行化，不影响正确性。
    """
    raw = f"{tenant_id}\x1f{kb_id}\x1f{doc_id}".encode("utf-8")
    return int.from_bytes(hashlib.sha256(raw).digest()[:8], "big", signed=True)


async def acquire_document_lock(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> None:
    """取 document-scoped 的事务级 advisory lock（D12）。**两个写入方共用这一处。**

    `pg_advisory_xact_lock` 是**事务级**且**可重入**的：同一事务内重复取同一 key
    是无副作用的空操作。故调用方可以各自在「需要保护的第一条语句之前」取一次 ——
    不必把锁的持有范围推给上游编排。这正是 `rebuild_chunks` 能在**读 span 之前**
    就先锁上的原因：随后 `replace_projection` 再取一次不会有任何代价。

    ⚠ 锁的**释放**绑在事务上（COMMIT / ROLLBACK），所以两个写入方都必须跑在一个
    真实事务里 —— `session_scope` / 路由侧的事务边界承担这件事。
    """
    await session.execute(
        sa_text("SELECT pg_advisory_xact_lock(:k)"),
        {"k": advisory_key(tenant_id, kb_id, doc_id)},
    )


def _in_range(v: float) -> bool:
    return _BBOX_MIN <= v <= _BBOX_MAX


def _in_int32(v: int) -> bool:
    return _INT32_MIN <= v <= _INT32_MAX


def _require_scope_widths(tenant_id: str, kb_id: str, doc_id: str) -> None:
    """作用域三列的列宽前置校验。**各写入通道共用**（`validate_inputs` / 写回 /
    `service.tasks` 的任务面）。

    这三个值由客户端直接提供，超长会让 asyncpg 在 flush 时抛 DataError —— 调用方
    看到的是 500 而不是 400，故必须在校验期拦。列宽（64）不在这里写死：由
    `storage.models.require_column_widths` 直接读 ORM 的 `String(n)`，全仓一处定义。
    """
    require_column_widths(
        ParsedSpan,
        {"tenant_id": tenant_id, "kb_id": kb_id, "doc_id": doc_id},
    )


def _require_reference_id_len(chunk_index: int, value: str | None) -> None:
    """`reference_id` 的列宽前置校验。**两条写入通道共用**。

    `None` 意为「不改这一项」，不是违规。同样的 `len()` code point 口径。
    """
    if value is not None and len(value) > _REFERENCE_ID_MAX_LEN:
        raise ValidationError(
            f"reference_id 超过 {_REFERENCE_ID_MAX_LEN} 字符",
            detail={"chunk_index": chunk_index, "length": len(value)},
        )


def validate_inputs(
    drafts: list[SpanDraft],
    chunks: list[ChunkInput],
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
) -> None:
    """校验所有**将要落库**的值（spec §6.5 范围校验 + 列宽/精度前置）。

    spec §6.5 的划分是「形状归提取器、范围归 ingest」，本函数是范围那一侧。
    除此之外，还有几条**本是数据库兜底**的约束也一并前置到这里 —— 它们的触发者
    是**客户端形状的坏输入**，若交给 flush，冒出来的是 DB 异常，调用方看到的是
    500 而不是 400：

    - `parsed_chunks_pkey` 冲突（同请求内重复 `chunk_index`）
    - `reference_id` 列宽 `String(16)`
    - 作用域三列 `tenant_id` / `kb_id` / `doc_id` 的列宽 `String(64)`
      —— 这三个值**由客户端直接提供**，不是服务端派生的
    - `parsed_chunks.chunk_index` / `parsed_spans.page_idx` / `parsed_spans.text_level`
      的 `Integer`(int4) 范围 —— 越界值是 asyncpg 的 DataError。注意 `/spans:batch`
      **不过这里**（它只读、不写），它的越界 `chunk_index` 死在 `IN (...)` 的参数
      绑定上，改由请求 DTO 的 `field_validator` 拦下（见 `api/routers/spans.py`）
    - `parsed_spans.span_type` 的列宽 `String(32)` —— 它由 content_list 的 `type`
      经 `str()` 得来，同样是客户端可控的值
    - `time_start` / `time_end` 的 `Numeric(10, 3)` 精度
      （超出是 numeric field overflow。上界按 PG 赋值时的**舍入**口径取：放行线是
      `|t| < 9999999.9995`，不是 `|t| < 1e7`）

    这份清单是**穷举**：库里还有别的约束（`uq_spans_doc_order`、
    `uq_cs_ordinal`、两条复合外键、`NOT NULL`）不由这里把关 —— 它们的输入形状
    由提取器与写入逻辑自身保证，客户端无法构造出违反它们的请求。

    纯函数，不接触 DB。违反即抛 ValidationError，调用方负责回滚。
    """
    _require_scope_widths(tenant_id, kb_id, doc_id)

    known = {d.reading_order for d in drafts}
    if len(known) != len(drafts):
        raise ValidationError("同一批 drafts 内 reading_order 重复")

    for d in drafts:
        if d.page_idx is not None and d.page_idx < 0:
            raise ValidationError(
                "page_idx 不能为负", detail={"reading_order": d.reading_order, "page_idx": d.page_idx}
            )
        # 上界：page_idx 列是 Integer(int4)。负数一侧由上面那条先拦下（措辞更具体），
        # 这里补的是另一半 —— 越过 int4 上界的值在 flush 时是 DataError → 500。
        if d.page_idx is not None and not _in_int32(d.page_idx):
            raise ValidationError(
                "page_idx 超出 int4 可表示范围",
                detail={"reading_order": d.reading_order, "page_idx": d.page_idx},
            )
        # text_level 列同样是 Integer(int4)，且与 page_idx **完全同源** —— 都是
        # 客户端 content_list 的 `item.get(...)` 原样透传，客户端能构造出越界请求。
        # 这里只做**范围**守卫（int4 能表示的区间两端），不做**语义**守卫：「层级
        # 必须是正整数」（I2）是消费侧的判据、归 T3，而 `-1` 这类值能正常落库、
        # 不产生 DB 异常，不在本函数要挡的那一类里。
        if d.text_level is not None and not _in_int32(d.text_level):
            raise ValidationError(
                "text_level 超出 int4 可表示范围",
                detail={"reading_order": d.reading_order, "text_level": d.text_level},
            )
        # 列宽：span_type 是 String(32)，且取值直接来自客户端的 content_list
        if len(d.span_type) > _SPAN_TYPE_MAX_LEN:
            raise ValidationError(
                f"span_type 超过 {_SPAN_TYPE_MAX_LEN} 字符",
                detail={
                    "reading_order": d.reading_order,
                    "length": len(d.span_type),
                },
            )
        if d.bbox:
            if len(d.bbox) != 4:
                raise ValidationError("bbox 长度必须为 4")
            x0, y0, x1, y1 = d.bbox
            if not all(_in_range(v) for v in d.bbox):
                raise ValidationError(
                    "bbox 四点必须落在 [0, 1000]", detail={"bbox": d.bbox}
                )
            if x0 > x1 or y0 > y1:
                raise ValidationError("bbox 必须满足 x0<=x1 且 y0<=y1", detail={"bbox": d.bbox})
        if d.time_start is not None and d.time_start < 0:
            raise ValidationError("time_start 不能为负")
        if d.time_start is not None and d.time_end is not None and d.time_end < d.time_start:
            raise ValidationError("time_end 不能小于 time_start")
        # 精度上界：Numeric(10, 3) 装不下 |t| >= 9999999.9995 的值（1e12 这类大数，
        # 以及舍入后进位的 9999999.9996，都是 500 的来源）
        for field_name, t in (("time_start", d.time_start), ("time_end", d.time_end)):
            if t is not None and abs(t) >= _TIME_ABS_MAX:
                raise ValidationError(
                    f"{field_name} 超出 Numeric(10,3) 可表示范围（|t| < 9999999.9995）",
                    detail={
                        "reading_order": d.reading_order,
                        "field": field_name,
                        "value": t,
                    },
                )

    seen_chunk_indexes: set[int] = set()
    for chunk in chunks:
        # 列是 Integer(int4)：越界值（如 2**31）在 flush 时是 DataError → 500。
        # 两个端点都覆盖：写入侧靠这里，/spans:batch 靠 DTO 的 field_validator。
        if not _in_int32(chunk.chunk_index):
            raise ValidationError(
                "chunk_index 超出 int4 可表示范围",
                detail={"chunk_index": chunk.chunk_index},
            )

        # PK 是 (tenant, kb, doc, chunk_index)：同请求内重复会在 flush 时炸成
        # IntegrityError（parsed_chunks_pkey）—— 客户端形状的坏输入不该是 500。
        if chunk.chunk_index in seen_chunk_indexes:
            raise ValidationError(
                "同一请求内 chunk_index 重复",
                detail={"chunk_index": chunk.chunk_index},
            )
        seen_chunk_indexes.add(chunk.chunk_index)

        # 列是 String(16)：超长会让 asyncpg 在 flush 时抛 DataError —— 同样前置为 400。
        _require_reference_id_len(chunk.chunk_index, chunk.reference_id)

        content_len = len(chunk.content)
        seen_ro: set[int] = set()
        for ref in chunk.spans:
            if ref.reading_order not in known:
                raise ValidationError(
                    "chunk 引用了本批不存在的 span",
                    detail={"chunk_index": chunk.chunk_index, "reading_order": ref.reading_order},
                )
            if ref.reading_order in seen_ro:
                raise ValidationError(
                    "同一 chunk 内 reading_order 重复",
                    detail={"chunk_index": chunk.chunk_index, "reading_order": ref.reading_order},
                )
            seen_ro.add(ref.reading_order)

            if (ref.text_start is None) != (ref.text_end is None):
                raise ValidationError(
                    "text_start/text_end 必须同时给出或同时为 null",
                    detail={"chunk_index": chunk.chunk_index},
                )
            if ref.text_start is not None and ref.text_end is not None:
                if ref.text_start < 0 or ref.text_end > content_len:
                    raise ValidationError(
                        "text 区间越界",
                        detail={
                            "chunk_index": chunk.chunk_index,
                            "text_start": ref.text_start,
                            "text_end": ref.text_end,
                            "content_len": content_len,
                        },
                    )
                if ref.text_start > ref.text_end:
                    raise ValidationError(
                        "text_start 不能大于 text_end",
                        detail={"chunk_index": chunk.chunk_index},
                    )


def _sanitized_span_text(d: SpanDraft) -> dict[str, str | None]:
    """写库兜底：抽取器已清洗，这里防 rebuild / 内容富化等旁路把控制字符带回来。

    PG 的 text 存不下 NUL（0x00），漏一个就整批 INSERT 回滚 —— 见
    `domain/text_sanitize.py`。
    """
    return {
        "text": clean_text(d.text),
        "caption": clean_text(d.caption),
        "footnote": clean_text(d.footnote),
        "list_items": clean_text(d.list_items),
    }


async def replace_projection(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    drafts: list[SpanDraft],
    chunks: list[ChunkInput],
    media_kind: MediaKind = "document",
) -> ReplaceResult:
    """单事务全替换（spec §7.1）。**恒覆盖三张表**，无例外。

    `media_kind` 只影响 `degraded_span_count` 的口径（spec §8.2）：该计数是
    「无 `page_idx` 的**文档类** span 数」，av 的 span 一律不计入 —— 由调用方
    显式传入，不靠「`page_idx` 为空」之类的形状去猜：av 分组的 `start`/`end`
    允许为 `null`（spec §6.2 空值直通），此时它与「缺 `page_idx` 的文档 span」
    在字段上完全同形，猜必然猜错。
    """
    validate_inputs(drafts, chunks, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id)

    scope = (tenant_id, kb_id, doc_id)

    # D12：document-scoped 串行化。必须在 DELETE 之前获取。
    # 若调用方（rebuild）已经读过 span，它**必然**已经先取过同一把锁（可重入 ⇒ 这里空操作）。
    await acquire_document_lock(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )

    # 顺序不可交换：先删关系表，使删除顺序不依赖级联配置
    for model in (ParsedChunkSpan, ParsedSpan, ParsedChunk):
        await session.execute(
            delete(model).where(
                model.tenant_id == scope[0],
                model.kb_id == scope[1],
                model.doc_id == scope[2],
            )
        )

    span_rows = [
        ParsedSpan(
            tenant_id=tenant_id,
            kb_id=kb_id,
            doc_id=doc_id,
            content_index=d.content_index,
            span_type=d.span_type,
            page_idx=d.page_idx,
            bbox=list(d.bbox),
            origin="top-left",
            time_start=d.time_start,
            time_end=d.time_end,
            **_sanitized_span_text(d),
            text_level=d.text_level,
            reading_order=d.reading_order,
        )
        for d in drafts
    ]
    session.add_all(span_rows)
    await session.flush()  # 取得 span_id

    by_order = {row.reading_order: row.span_id for row in span_rows}

    chunk_rows = [
        ParsedChunk(
            tenant_id=tenant_id,
            kb_id=kb_id,
            doc_id=doc_id,
            chunk_index=c.chunk_index,
            reference_id=c.reference_id,
            content=strip_control_chars(c.content),
            file_source=c.file_source,
        )
        for c in chunks
    ]
    session.add_all(chunk_rows)

    relation_rows = [
        ParsedChunkSpan(
            tenant_id=tenant_id,
            kb_id=kb_id,
            doc_id=doc_id,
            chunk_index=c.chunk_index,
            span_id=by_order[ref.reading_order],
            ordinal=ordinal,  # 数组下标即 ordinal：恒为 [0, N) 连续无洞
            text_start=ref.text_start,
            text_end=ref.text_end,
        )
        for c in chunks
        for ordinal, ref in enumerate(c.spans)
    ]
    session.add_all(relation_rows)
    await session.flush()

    # spec §8.2：只数**文档类**里没有 page_idx 的。av 的 span 恒无 page_idx
    # （§6.2 构造保证），若也计入，每次视频入库都会稳定报出一堆假降级。
    degraded = (
        sum(1 for d in drafts if d.page_idx is None)
        if media_kind == "document"
        else 0
    )
    if degraded:
        logger.warning(
            "degraded_spans_without_location",
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
            media_kind=media_kind, count=degraded,
        )

    return ReplaceResult(
        span_count=len(span_rows),
        chunk_count=len(chunk_rows),
        relation_count=len(relation_rows),
        degraded_span_count=degraded,
    )


async def delete_projection(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
) -> dict[str, int]:
    """删除单文档的整份投影（三张表），返回各表实际删除行数。

    与 `replace_projection` 的全替换共用同一把文档锁：平台归档/删除文档时，
    不能与并发的 ingest/rebuild 交错。**只删投影，不删 ingest 任务行** ——
    任务行是历史与质量观测的载体，不是检索数据。

    幂等：文档本来就没有投影时，三张表都删 0 行并正常返回（不是 404）。
    """
    await acquire_document_lock(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    counts: dict[str, int] = {}
    # 顺序与 `replace_projection` 一致：先关系表，再 span/chunk。
    for key, model in (
        ("chunk_spans", ParsedChunkSpan),
        ("spans", ParsedSpan),
        ("chunks", ParsedChunk),
    ):
        result = await session.execute(
            delete(model).where(
                model.tenant_id == tenant_id,
                model.kb_id == kb_id,
                model.doc_id == doc_id,
            )
        )
        counts[key] = result.rowcount or 0
    return counts


@dataclass(frozen=True)
class ChunkContentUpdate:
    """一行 chunk 的原地改动。`None` 一律表示「不改这一项」。

    `anchor_patch` 用**锚点侧键名**（`aext` / `page` / `table_cols` …），
    由 `patch_file_source` 负责合并与重建 —— **不允许调用方直接塞整串**：
    绕过 `build_file_source` 就等于绕过 240 字节降级链。
    """

    chunk_index: int
    content: str | None = None
    anchor_patch: Mapping[str, object] = field(default_factory=dict)
    reference_id: str | None = None


@dataclass(frozen=True)
class UpdateResult:
    updated: int                  # 真正产生 UPDATE 的行数
    degraded: int                 # 锚点重建触发降级链的次数
    unchanged: int                # 补丁与现值相同、未产生 UPDATE 的行数
    anchor_patches_skipped: int   # 锚点串解不开、跳过补丁的行数（外部形状；有损，必须可观测）


async def update_chunk_contents(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    updates: Sequence[ChunkContentUpdate],
) -> UpdateResult:
    """原地改 `parsed_chunks` 的 `content` / `file_source` / `reference_id`（spec §5.4）。

    与 `replace_projection` 的全替换是两种语义：全替换会换一批 `span_id`，
    而写回必须保持 P2 定稿的编号与关系（P2 spec 不变量 13）。

    **七条契约**（`tests/test_service_enrich.py` 逐条守护；契约 1 的「对账列 `updated_at`」半条
    另见 `tests/test_repository_delivery.py`）：

    1. 业务列只改 `content` / `reference_id` / `file_source`，并**重新盖写对账列
       `updated_at`**（交付对账口径：任何真发生的改写都要前移）—— 恒不增删行、
       不动 `chunk_index`、不碰 `parsed_chunk_spans`；
    2. `chunk_index` 有一个不存在 ⇒ **整批失败**（不静默跳过：静默跳过的后果是
       「内容丢了还不报」）；
    3. 锚点改动一律经 `build_file_source`（240 字节降级链不可绕过）；
    4. document-scoped advisory lock **早于**本次调用的任何读写（与全替换互斥）；
    5. 锚点串解不开（`FileSourceParseError`）⇒ 跳过该行补丁 + 原串不动 + content
       照改 + 计数 + 告警；
    6. `reference_id` > 16 / 作用域三列 > 64 ⇒ **校验期** `ValidationError`
       （不留给 flush 期的 DataError → 500）；
    7. 带偏移（`text_start` 非空）的行**禁改 `content`**（偏移会静默失效，
       要改正文请走 `rebuild_chunks`）。
    """
    if not updates:
        return UpdateResult(updated=0, degraded=0, unchanged=0, anchor_patches_skipped=0)

    # 契约 6：宽度在**校验期**拦住，不让 asyncpg 在 flush 期抛 DataError → 500
    # （P2 spec D14 已把这条列为既有纪律）。规则与 `validate_inputs` **同一份实现**，
    # 免得 `16` 这个字面量与作用域宽度规则各写两遍、文案各自分叉。
    #
    # ⚠ 位置：必须在**读现有行之前**。作用域列本身就是 `String(64)`，超宽的作用域
    # 在库里**必然一行都匹配不到** ⇒ 若排在下面的 missing 检查之后，这段就是永不
    # 触发的死代码，调用方拿到的会是误导性的「chunk_index 不存在」。
    for update_item in updates:
        _require_reference_id_len(update_item.chunk_index, update_item.reference_id)
    _require_scope_widths(tenant_id, kb_id, doc_id)

    indexes = [u.chunk_index for u in updates]
    # 与 `validate_inputs` 同款的 seen 集合：`indexes.count(i)` 是 O(n²)，
    # 而文档级富化的 updates 动辄上千行。
    duplicated: list[int] = []
    seen_indexes: set[int] = set()
    for i in indexes:
        if i in seen_indexes and i not in duplicated:
            duplicated.append(i)
        seen_indexes.add(i)
    if duplicated:
        raise ValidationError(
            "updates 里 chunk_index 重复（同一行被改两次，谁赢取决于顺序）",
            detail={"duplicated": sorted(duplicated)},
        )

    # 与全替换路径互斥：写回同样跨越「读现有行 → 写」两步
    await acquire_document_lock(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )

    rows = (
        await session.execute(
            select(ParsedChunk.chunk_index, ParsedChunk.file_source).where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
                ParsedChunk.chunk_index.in_(indexes),
            )
        )
    ).all()
    existing = {row.chunk_index: row.file_source for row in rows}

    missing = sorted(set(indexes) - set(existing))
    if missing:
        raise ValidationError(
            "chunk_index 不存在（写回不允许新建行）",
            detail={"missing": missing, "count": len(missing)},
        )

    # 契约 7：带偏移的行不许改 content。`text_start`/`text_end` 是 content 的**派生值**，
    # 改了 content 它们就静默失效，而库里没有任何东西会提示 —— 受影响的只有文本路径的行
    # （契约类占位行的偏移本就是 None）。要改正文请走 rebuild_chunks，那里偏移会重算。
    content_indexes = [u.chunk_index for u in updates if u.content is not None]
    if content_indexes:
        offset_rows = (
            await session.execute(
                select(ParsedChunkSpan.chunk_index)
                .where(
                    ParsedChunkSpan.tenant_id == tenant_id,
                    ParsedChunkSpan.kb_id == kb_id,
                    ParsedChunkSpan.doc_id == doc_id,
                    ParsedChunkSpan.chunk_index.in_(content_indexes),
                    ParsedChunkSpan.text_start.is_not(None),
                )
                .distinct()
            )
        ).scalars().all()
        if offset_rows:
            raise ValidationError(
                "这些 chunk 的 span 引用带偏移，改 content 会让偏移静默失效；"
                "要改正文请走重切片（rebuild_chunks）",
                detail={"chunk_indexes": sorted(offset_rows)},
            )

    updated = degraded = unchanged = skipped = 0
    for update_item in updates:
        values: dict[str, object] = {}
        if update_item.content is not None:
            values["content"] = strip_control_chars(update_item.content)
        if update_item.reference_id is not None:
            values["reference_id"] = update_item.reference_id
        if update_item.anchor_patch:
            try:
                new_fs, did_degrade = patch_file_source(
                    existing[update_item.chunk_index], update_item.anchor_patch
                )
            except FileSourceParseError as exc:
                # **只接住「串解不开」这一种**（外部调用方经 /spans:ingest 塞进来的形状，
                # 含 `notes`/`ehint`/`anchor_src` 等本项目产出侧不写的键）：
                # 跳过这一行的锚点补丁、file_source 原样不动，content 照常改。
                # 不整批失败 —— P3b 的内容富化不该被无关的锚点问题挡住；
                # 不静默 —— 这是有损动作，必须计数 + 告警（spec §5.4 契约 5）。
                # ⚠ 补丁**键名写错**抛的是普通 `ValidationError`，不在这个 except 里 ——
                # 那是调用方代码 bug，必须原样冒出去（否则会伪装成外部数据问题）。
                skipped += 1
                logger.warning(
                    "anchor_patch_skipped_unparsable",
                    tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                    chunk_index=update_item.chunk_index, reason=exc.message,
                )
            else:
                if did_degrade:
                    degraded += 1
                if new_fs != existing[update_item.chunk_index]:
                    values["file_source"] = new_fs

        if not values:
            unchanged += 1
            continue
        # 交付对账：任何**真发生**的原地改写都要前移 updated_at。
        # 放在「values 为空就 continue」之后 —— 否则「没改」的行也会被记成改过。
        values["updated_at"] = func.now()
        await session.execute(
            update(ParsedChunk)
            .where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
                ParsedChunk.chunk_index == update_item.chunk_index,
            )
            .values(**values)
        )
        updated += 1

    return UpdateResult(
        updated=updated, degraded=degraded, unchanged=unchanged,
        anchor_patches_skipped=skipped,
    )


async def fetch_spans_by_doc(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> list[SpanRecord]:
    """读一个文档的全部 span（按 `reading_order` 升序）—— P2 切片的输入。

    与 `fetch_spans_for_chunks` 的区别是**不需要 chunk_index**：切片发生在 chunk 存在之前。
    """
    stmt = (
        select(ParsedSpan)
        .where(
            ParsedSpan.tenant_id == tenant_id,
            ParsedSpan.kb_id == kb_id,
            ParsedSpan.doc_id == doc_id,
        )
        .order_by(ParsedSpan.reading_order)
    )
    rows = (await session.execute(stmt)).scalars().all()
    return [
        SpanRecord(
            content_index=r.content_index,
            reading_order=r.reading_order,
            span_type=r.span_type,
            page_idx=r.page_idx,
            bbox=list(r.bbox),
            time_start=float(r.time_start) if r.time_start is not None else None,
            time_end=float(r.time_end) if r.time_end is not None else None,
            text=r.text,
            caption=r.caption,
            footnote=r.footnote,
            list_items=r.list_items,
            text_level=r.text_level,
        )
        for r in rows
    ]


@dataclass(frozen=True)
class SpanRow:
    """反查结果的一行。"""

    span_id: int
    span_type: str
    page_idx: int | None
    bbox: list[float]
    origin: str
    time_start: float | None
    time_end: float | None
    ordinal: int
    text_start: int | None
    text_end: int | None


async def fetch_spans_for_chunks(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    items: list[tuple[str, int]],
) -> dict[tuple[str, int], list[SpanRow]]:
    """按 (doc_id, chunk_index) 批量取 span 位置。

    按 doc_id 分组，每 doc 一次 SQL（消除 N+1）。响应顺序由调用方恢复 ——
    本函数返回的是 dict，不承载顺序语义。
    """
    by_doc: dict[str, list[int]] = {}
    for doc_id, chunk_index in items:
        by_doc.setdefault(doc_id, []).append(chunk_index)

    out: dict[tuple[str, int], list[SpanRow]] = {(d, i): [] for d, i in items}

    for doc_id, chunk_indexes in by_doc.items():
        stmt = (
            select(
                ParsedChunkSpan.chunk_index,
                ParsedChunkSpan.ordinal,
                ParsedChunkSpan.text_start,
                ParsedChunkSpan.text_end,
                ParsedSpan.span_id,
                ParsedSpan.span_type,
                ParsedSpan.page_idx,
                ParsedSpan.bbox,
                ParsedSpan.origin,
                ParsedSpan.time_start,
                ParsedSpan.time_end,
            )
            .join(
                ParsedSpan,
                (ParsedSpan.tenant_id == ParsedChunkSpan.tenant_id)
                & (ParsedSpan.kb_id == ParsedChunkSpan.kb_id)
                & (ParsedSpan.doc_id == ParsedChunkSpan.doc_id)
                & (ParsedSpan.span_id == ParsedChunkSpan.span_id),
            )
            .where(
                ParsedChunkSpan.tenant_id == tenant_id,
                ParsedChunkSpan.kb_id == kb_id,
                ParsedChunkSpan.doc_id == doc_id,
                ParsedChunkSpan.chunk_index.in_(chunk_indexes),
            )
            .order_by(ParsedChunkSpan.chunk_index, ParsedChunkSpan.ordinal)
        )
        for row in (await session.execute(stmt)).all():
            out[(doc_id, row.chunk_index)].append(
                SpanRow(
                    span_id=row.span_id,
                    span_type=row.span_type,
                    page_idx=row.page_idx,
                    bbox=list(row.bbox),
                    origin=row.origin,
                    time_start=float(row.time_start) if row.time_start is not None else None,
                    time_end=float(row.time_end) if row.time_end is not None else None,
                    ordinal=row.ordinal,
                    text_start=row.text_start,
                    text_end=row.text_end,
                )
            )
    return out


@dataclass(frozen=True)
class ChunkRecord:
    """`parsed_chunks` 的一行 —— P3b 的读口单位。

    **刻意不带 `spans`**：P3b 只用得到「改哪一行、那一行的锚点串是什么」，
    而 chunk→span 的关联是 P1 的读口（`fetch_spans_for_chunks`）负责的。
    两件事混在一个读口里，会让只想拿锚点的调用方为一次 join 付代价。
    """

    chunk_index: int
    content: str
    file_source: str
    reference_id: str | None


@dataclass(frozen=True)
class IngestTaskSnapshot:
    """最近一次摄取任务的最小读模型（解析质量报告读口用）。

    `quality_report` 原样带出，**不在这里做三态合并**：`None` = 没跑 / 该路径
    不产报告；`{}` = 跑过零；有值 = 报告。消费侧必须自己判 `is None`。
    """

    task_id: str
    status: str
    quality_report: dict | None


@dataclass(frozen=True)
class QualityAnomaly:
    """一条「解析质量差」的任务（观测档：只提示，不拦截）。"""

    task_id: str
    kb_id: str
    doc_id: str
    quality_report: dict
    occurred_at: datetime | None


async def fetch_chunks_by_doc(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> list[ChunkRecord]:
    """按 `(tenant, kb, doc)` 列出全部 chunk，**按 `chunk_index` 升序**。

    不返回 span 关联（见 `ChunkRecord`）。**未知文档返回空列表**，不抛 ——
    「没入过库」与「不存在」在投影表里是同一件事，调用方自己区分不了，
    也不该在这里被一个 404 误导。
    """
    _require_scope_widths(tenant_id, kb_id, doc_id)
    rows = (
        await session.execute(
            select(
                ParsedChunk.chunk_index,
                ParsedChunk.content,
                ParsedChunk.file_source,
                ParsedChunk.reference_id,
            )
            .where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
            )
            .order_by(ParsedChunk.chunk_index)
        )
    ).all()
    return [
        ChunkRecord(
            chunk_index=r.chunk_index,
            content=r.content,
            file_source=r.file_source,
            reference_id=r.reference_id,
        )
        for r in rows
    ]


async def fetch_chunk_by_index(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    chunk_index: int,
) -> ChunkRecord | None:
    """按 `(tenant, kb, doc, chunk_index)` 取**单条** chunk 投影。

    与 `fetch_chunks_by_doc` 同一作用域条件 + 主键收敛到一行。**不存在返回
    `None`**（与 `fetch_chunks_by_doc` 的「空列表」同口径：调用方不该为一次
    查询拿 404）。跨度定位读口要的是 chunk 的 `file_source`，用它做「旧引用
    是否仍指向同一 chunk」的一致性校验。
    """
    _require_scope_widths(tenant_id, kb_id, doc_id)
    row = (
        await session.execute(
            select(
                ParsedChunk.chunk_index,
                ParsedChunk.content,
                ParsedChunk.file_source,
                ParsedChunk.reference_id,
            ).where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
                ParsedChunk.chunk_index == chunk_index,
            )
        )
    ).first()
    if row is None:
        return None
    return ChunkRecord(
        chunk_index=row.chunk_index,
        content=row.content,
        file_source=row.file_source,
        reference_id=row.reference_id,
    )


async def fetch_latest_ingest_task(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> IngestTaskSnapshot | None:
    """按 `(tenant, kb, doc)` 取**最近一次**摄取任务。

    `created_at` 同秒时用 `task_id` 兜底定序（UUID 无时间语义，只求稳定）。
    **没有任务返回 None** —— 与「有任务但 `quality_report` 为 NULL」是两档：
    前者 = 从未摄取，后者 = 跑过、没产报告。把两者合并，平台就会把「没跑」
    读成「跑过了」（或反过来）。
    """
    require_column_widths(
        IngestTask,
        {"tenant_id": tenant_id, "kb_id": kb_id, "doc_id": doc_id},
    )
    row = (
        await session.execute(
            select(
                IngestTask.task_id,
                IngestTask.status,
                IngestTask.quality_report,
            )
            .where(
                IngestTask.tenant_id == tenant_id,
                IngestTask.kb_id == kb_id,
                IngestTask.doc_id == doc_id,
            )
            .order_by(IngestTask.created_at.desc(), IngestTask.task_id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return IngestTaskSnapshot(
        task_id=str(row.task_id),
        status=row.status,
        quality_report=row.quality_report,
    )


async def fetch_latest_ingest_tasks(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_ids: list[str],
) -> dict[str, IngestTaskSnapshot]:
    """批量版 `fetch_latest_ingest_task`：一次 `DISTINCT ON (doc_id)` 取每文档最近任务。

    **未知文档不出现在返回 dict 里**（不是补一个空快照）—— 调用方据此区分
    「从未摄取」与「摄取过但没报告」。重复 id 去重；空列表直接返回空 dict
    （不向 DB 发一条 `IN ()`）。
    """
    ids = list(dict.fromkeys(
        str(d).strip() for d in doc_ids if str(d).strip()
    ))
    if not ids:
        return {}
    for doc_id in ids:
        require_column_widths(
            IngestTask,
            {"tenant_id": tenant_id, "kb_id": kb_id, "doc_id": doc_id},
        )
    rows = (
        await session.execute(
            select(
                IngestTask.doc_id,
                IngestTask.task_id,
                IngestTask.status,
                IngestTask.quality_report,
            )
            .where(
                IngestTask.tenant_id == tenant_id,
                IngestTask.kb_id == kb_id,
                IngestTask.doc_id.in_(ids),
            )
            .distinct(IngestTask.doc_id)
            .order_by(
                IngestTask.doc_id,
                IngestTask.created_at.desc(),
                IngestTask.task_id.desc(),
            )
        )
    ).all()
    return {
        r.doc_id: IngestTaskSnapshot(
            task_id=str(r.task_id),
            status=r.status,
            quality_report=r.quality_report,
        )
        for r in rows
    }


async def fetch_bad_quality_tasks(
    session: AsyncSession, *, tenant_id: str, kb_ids: list[str] | None = None,
    since: datetime | None = None, limit: int = 50,
) -> list[QualityAnomaly]:
    """最近 `verdict='bad'` 的摄取任务（数据运营异常清单用）。

    **只读观测面**：质量档位为 `bad` 不改变任务结论，也不做任何拦截。
    按 `updated_at` 倒序、最多 `limit` 条；`kb_ids` 为空 = 租户全量。
    """
    stmt = select(
        IngestTask.task_id,
        IngestTask.kb_id,
        IngestTask.doc_id,
        IngestTask.quality_report,
        IngestTask.updated_at,
    ).where(
        IngestTask.tenant_id == tenant_id,
        IngestTask.quality_report["verdict"].astext == "bad",
    )
    if kb_ids:
        stmt = stmt.where(IngestTask.kb_id.in_(list(kb_ids)))
    if since is not None:
        stmt = stmt.where(IngestTask.updated_at >= since)
    stmt = stmt.order_by(IngestTask.updated_at.desc()).limit(max(1, int(limit)))
    rows = (await session.execute(stmt)).all()
    return [
        QualityAnomaly(
            task_id=str(r.task_id),
            kb_id=r.kb_id,
            doc_id=r.doc_id,
            quality_report=r.quality_report or {},
            occurred_at=r.updated_at,
        )
        for r in rows
    ]


# ── 交付面读口（design §4.2 / §4.5）────────────────────────────────────────────
#
# 与 P1 读口（`fetch_spans_for_chunks`）分开：那个带 `span_id` / `origin` / 时间轴，
# 受不变量 3 约束**不得透出**；交付面另选 `content_index` / `reading_order`（跨重传稳定）。
# 两条读口的 SELECT 各写各的，别互相改。

@dataclass(frozen=True)
class DeliverySpanRow:
    """交付面 spans[] 的一行 —— **刻意不带 `span_id`**。"""

    ordinal: int
    text_start: int | None
    text_end: int | None
    content_index: int
    reading_order: int
    span_type: str
    page_idx: int | None
    bbox: list[float]


@dataclass(frozen=True)
class DeliveryChunkRow:
    """交付面 chunks[] 的一行（含 spans 联表）。"""

    chunk_index: int
    content: str
    file_source: str
    reference_id: str | None
    spans: list[DeliverySpanRow]


@dataclass(frozen=True)
class DocProjectionMeta:
    """`(tenant, kb, doc)` 的投影聚合。空投影 = `(0, None)`。"""

    chunk_count: int
    updated_at: datetime | None


@dataclass(frozen=True)
class DocListRow:
    doc_id: str
    chunk_count: int
    updated_at: datetime


async def fetch_delivery_chunks(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> list[DeliveryChunkRow]:
    """一份文档的全部 chunk + span 联表（稳定坐标、无 span_id），按 chunk_index 升序。"""
    _require_scope_widths(tenant_id, kb_id, doc_id)
    chunk_rows = (
        await session.execute(
            select(
                ParsedChunk.chunk_index,
                ParsedChunk.content,
                ParsedChunk.file_source,
                ParsedChunk.reference_id,
            )
            .where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
            )
            .order_by(ParsedChunk.chunk_index)
        )
    ).all()

    by_chunk: dict[int, list[DeliverySpanRow]] = {r.chunk_index: [] for r in chunk_rows}
    if chunk_rows:
        stmt = (
            select(
                ParsedChunkSpan.chunk_index,
                ParsedChunkSpan.ordinal,
                ParsedChunkSpan.text_start,
                ParsedChunkSpan.text_end,
                ParsedSpan.content_index,
                ParsedSpan.reading_order,
                ParsedSpan.span_type,
                ParsedSpan.page_idx,
                ParsedSpan.bbox,
            )
            .join(
                ParsedSpan,
                (ParsedSpan.tenant_id == ParsedChunkSpan.tenant_id)
                & (ParsedSpan.kb_id == ParsedChunkSpan.kb_id)
                & (ParsedSpan.doc_id == ParsedChunkSpan.doc_id)
                & (ParsedSpan.span_id == ParsedChunkSpan.span_id),
            )
            .where(
                ParsedChunkSpan.tenant_id == tenant_id,
                ParsedChunkSpan.kb_id == kb_id,
                ParsedChunkSpan.doc_id == doc_id,
                ParsedChunkSpan.chunk_index.in_(list(by_chunk)),
            )
            .order_by(ParsedChunkSpan.chunk_index, ParsedChunkSpan.ordinal)
        )
        for row in (await session.execute(stmt)).all():
            by_chunk[row.chunk_index].append(
                DeliverySpanRow(
                    ordinal=row.ordinal,
                    text_start=row.text_start,
                    text_end=row.text_end,
                    content_index=row.content_index,
                    reading_order=row.reading_order,
                    span_type=row.span_type,
                    page_idx=row.page_idx,
                    bbox=list(row.bbox),
                )
            )
    return [
        DeliveryChunkRow(
            chunk_index=r.chunk_index,
            content=r.content,
            file_source=r.file_source,
            reference_id=r.reference_id,
            spans=by_chunk[r.chunk_index],
        )
        for r in chunk_rows
    ]


async def fetch_doc_projection_meta(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> DocProjectionMeta:
    """投影聚合：`COUNT(*)` + `MAX(updated_at)`（design §4.3 的量化口径）。"""
    _require_scope_widths(tenant_id, kb_id, doc_id)
    count, updated = (
        await session.execute(
            select(func.count(), func.max(ParsedChunk.updated_at)).where(
                ParsedChunk.tenant_id == tenant_id,
                ParsedChunk.kb_id == kb_id,
                ParsedChunk.doc_id == doc_id,
            )
        )
    ).one()
    return DocProjectionMeta(chunk_count=int(count), updated_at=updated)


async def count_doc_spans(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> int:
    """`parsed_spans` 的**表行数**（不是 chunk→span 引用数 —— 两者可以不等）。"""
    _require_scope_widths(tenant_id, kb_id, doc_id)
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(ParsedSpan)
                .where(
                    ParsedSpan.tenant_id == tenant_id,
                    ParsedSpan.kb_id == kb_id,
                    ParsedSpan.doc_id == doc_id,
                )
            )
        ).scalar_one()
    )


async def list_docs_with_chunks(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    cursor: str | None = None,
    limit: int = 100,
) -> list[DocListRow]:
    """按 `(tenant, kb)` 聚合出**有投影**的文档（doc_id 升序、游标分页）。

    数据源是**投影**不是任务表：`/chunks:rebuild` 改投影但不写任务行，
    任务表不是投影的完整名录（design §4.5）。
    """
    conds = [ParsedChunk.tenant_id == tenant_id, ParsedChunk.kb_id == kb_id]
    if cursor:
        conds.append(ParsedChunk.doc_id > cursor)
    rows = (
        await session.execute(
            select(
                ParsedChunk.doc_id,
                func.count(),
                func.max(ParsedChunk.updated_at),
            )
            .where(*conds)
            .group_by(ParsedChunk.doc_id)
            .order_by(ParsedChunk.doc_id)
            .limit(limit)
        )
    ).all()
    return [DocListRow(doc_id=r[0], chunk_count=int(r[1]), updated_at=r[2]) for r in rows]
