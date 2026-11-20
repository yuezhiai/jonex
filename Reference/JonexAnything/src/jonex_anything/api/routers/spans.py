"""span 接口。

/spans:batch 是 **best-effort lookup**，不承担数据完整性校验：
chunk_index 写错与「该 chunk 真的没有 span」都返回 []，调用方无法区分 —— 刻意如此
（避免存在性泄露与过度耦合）。完整性错误由 /spans:ingest fail-fast 承担。
"""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, field_validator

from jonex_anything.api.deps import authorize
from jonex_anything.domain.span.extractor import (
    AUDIO_PAYLOAD_KEYS,
    AV_GROUP_KEYS,
    extract_spans,
)
from jonex_anything.domain.span.models import MediaKind
from jonex_anything.infra.db import session_scope
from jonex_anything.infra.settings import get_settings
from jonex_anything.kernel.errors import ValidationError
from jonex_anything.storage.repository import (
    ChunkInput,
    SpanRef,
    fetch_spans_for_chunks,
    replace_projection,
)

logger = structlog.get_logger(__name__)

router = APIRouter()

# chunk_index 落到 parsed_chunks.chunk_index（Integer / int4）。越界值不该走到 DB：
# /spans:ingest 由 repository.validate_inputs 拦（它是写入路径的统一校验点），
# 而 /spans:batch **只读、不过 validate_inputs** —— 它的越界值会死在
# `WHERE chunk_index IN (...)` 的参数绑定上（asyncpg DataError），从 500 冒出来。
# 故两个 DTO 都要有这一道，边界与 int4 一致（含端点）。
_INT32_MIN, _INT32_MAX = -(2**31), 2**31 - 1


def _require_int4_chunk_index(v: int) -> int:
    """int4 范围守卫。抛 ValueError 是**有意为之**的机制：FastAPI 会把它转成
    RequestValidationError，由 app.py 的处理器映射为 400（`ctx.error` 那层由
    jsonable_encoder 兜住序列化）。"""
    if not (_INT32_MIN <= v <= _INT32_MAX):
        raise ValueError(
            f"chunk_index 超出 int4 可表示范围（{_INT32_MIN}..{_INT32_MAX}）"
        )
    return v


def _require_meaningful_kb_id(v: str) -> str:
    """kb_id 不得为空（或纯空白）。

    kb_id 与 tenant_id 同类：都是**作用域值**。空串不是「未指定」，而是一个
    真实存在、却谁都不该用到的作用域 —— `/spans:batch` 会拿它去查一个空 KB
    （恒返回 []，调用方以为「该 chunk 没有 span」），`/spans:ingest` 则会往这个
    作用域里落数据。平台对 tenant 的纪律是「禁止无意义作用域值」
    （`api/deps.py` 的 FORBIDDEN_TENANTS 正是拦空串与几个哨兵值），kb_id 口径一致。

    机制同 int4 守卫：抛 ValueError → FastAPI 转 RequestValidationError →
    app.py 的处理器映射为 400。两个 DTO 都要有 —— 与 chunk_index 同样的理由：
    「哪个端点会 400」不该取决于走的是哪条路径。
    """
    if not v.strip():
        raise ValueError("kb_id 不能为空或纯空白")
    return v


def _require_meaningful_doc_id(v: str) -> str:
    """doc_id 不得为空（或纯空白）。

    与 kb_id 同一类：两者都是**作用域值**。doc_id 还更进一步 —— 它是**投影的
    scope key**，与 tenant_id / kb_id 一起构成 `parsed_*` 三张表的主键前缀，
    同时也是 advisory lock 的入参。空串不是「未指定」，而是一个真实存在、谁都
    不该用到的作用域：放它进来，`/spans:ingest` 会把**一整份投影**落进这个空
    作用域，而响应是 200 —— 坏请求伪装成成功写入（与 `_require_meaningful_kb_id`
    描述的是同一种失守，只是后果从「查不到」升级成「写进去」）。

    ⚠ **只加在写入侧**（IngestRequest）。`/spans:batch` 的 `BatchItem.doc_id`
    是**读**路径：空串在那里只是一次查不中的 lookup（恒返回 []，见模块 docstring
    的 best-effort 语义），既不写、也不泄露任何东西 —— 故**刻意不加**，不为了
    「两个 DTO 形状一致」而对称补上。这与 kb_id「两个 DTO 都要有」的理由不同：
    kb_id 的守卫拦的是「用空 KB 去查」这个无意义动作本身。

    机制同 int4 守卫：抛 ValueError → FastAPI 转 RequestValidationError →
    app.py 的处理器映射为 400。
    """
    if not v.strip():
        raise ValueError("doc_id 不能为空或纯空白")
    return v


def _carries_uninterpreted_content(payload: Any, media_kind: MediaKind) -> bool:
    """容器里是否还留着**提取器没能解释**的内容。

    判据**不是**「容器为真值」：`{"chapters": [], "segments": [], "slides": []}`
    就是真值，却是良构的空 VideoResult —— 对它提取出 0 个 span 是**正确答案**，
    不是形状漂移。拿真值当判据会让每次「视频确实没有章节」都报一次假告警，
    真信号被淹没。

    故 av 侧只认「已知分组键之外的**非空**值」：旧版 `{"type":"video", ...}` 桩
    （`type` / `video_path` 都不在分组集合里）照样命中，fork 把 `segments` 改名
    后新键（如 `segments_v2`）也照样命中。分组键集合从提取器导出（`AV_GROUP_KEYS`），
    不在这里另抄一份。

    **audio 同形、键集不同**（A11）：已知键 = `AUDIO_PAYLOAD_KEYS`
    （`language` / `duration` / `summary` / `groups`）—— `language="zh"`、
    `duration=219.5` 这类**真值元数据**不是「未解释内容」；键名漂移
    （`groups_v2` 之类）仍命中。两套键集各自从提取器导出，不在这里另抄。
    """
    if media_kind == "document":
        return bool(payload)  # 非空 list：每一项都该被解释成一个 span
    if not isinstance(payload, dict):
        return bool(payload)
    known_keys = AUDIO_PAYLOAD_KEYS if media_kind == "audio" else AV_GROUP_KEYS
    return any(
        key not in known_keys and value not in (None, "", [], {})
        for key, value in payload.items()
    )


class BatchItem(BaseModel):
    doc_id: str
    chunk_index: int

    @field_validator("chunk_index")
    @classmethod
    def _chunk_index_within_int4(cls, v: int) -> int:
        return _require_int4_chunk_index(v)


class BatchRequest(BaseModel):
    kb_id: str
    items: list[BatchItem] = Field(default_factory=list)

    @field_validator("kb_id")
    @classmethod
    def _kb_id_meaningful(cls, v: str) -> str:
        return _require_meaningful_kb_id(v)


class SpanOut(BaseModel):
    """`/spans:batch` 响应里的单条 span。

    ⚠ 字段集必须与 `storage.repository.SpanRow` **逐字对应**：响应由
    `SpanOut(**vars(r))` 直接构造，而 pydantic 默认 `extra="ignore"` ——
    给 SpanRow 新增字段时**不会报错，而是被静默丢弃**，响应少一列却无人察觉。
    `extra="forbid"` 把这种漂移变成当场响亮失败（响应的 payload-shape 用例
    只在有人真去改它时才红）。tests/test_api_batch.py 有两条用例钉住这一点：
    字段集相等，以及多出字段即抛 ValidationError。
    """

    model_config = ConfigDict(extra="forbid")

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


class BatchItemOut(BaseModel):
    doc_id: str
    chunk_index: int
    spans: list[SpanOut]


class BatchResponse(BaseModel):
    items: list[BatchItemOut]


@router.post("/spans:batch", response_model=BatchResponse)
async def batch_spans(
    body: BatchRequest, tenant_id: str = Depends(authorize)
) -> BatchResponse:
    max_items = get_settings().batch_max_items
    if len(body.items) > max_items:
        raise ValidationError(
            f"items 超过上限 {max_items}", detail={"count": len(body.items)}
        )

    if not body.items:
        return BatchResponse(items=[])

    # 保持请求顺序：先取出唯一键去重查询，再按原顺序（含重复项）拼回
    keys = [(i.doc_id, i.chunk_index) for i in body.items]
    async with session_scope() as session:
        found = await fetch_spans_for_chunks(
            session, tenant_id=tenant_id, kb_id=body.kb_id, items=list(dict.fromkeys(keys))
        )

    return BatchResponse(
        items=[
            BatchItemOut(
                doc_id=d,
                chunk_index=c,
                spans=[SpanOut(**vars(r)) for r in found.get((d, c), [])],
            )
            for d, c in keys
        ]
    )


class IngestSpanRef(BaseModel):
    reading_order: int
    text_start: int | None = None
    text_end: int | None = None


class IngestChunk(BaseModel):
    chunk_index: int
    content: str
    # 平台的位置锚点串，**原样快照**。⚠ 若将来由本项目产出或反解析它，先读
    # `docs/file-source-anchor-keys.md`：字符偏移的键名是缩写 `cstart`/`cend`
    # （不是 `char_start=`），且读取方**静默忽略未知键** —— 键名写错不会报错，只会永远读不回来。
    file_source: str
    reference_id: str | None = None
    spans: list[IngestSpanRef] = Field(default_factory=list)

    # 与 BatchItem 同一道守卫：这里其实是纵深防御（写入路径上 validate_inputs
    # 也会拦），但两个 DTO 的形状必须一致 —— 否则「哪个端点会 500」取决于
    # 调用的是哪条路径，正是本类缺陷难查的原因。
    @field_validator("chunk_index")
    @classmethod
    def _chunk_index_within_int4(cls, v: int) -> int:
        return _require_int4_chunk_index(v)


class IngestRequest(BaseModel):
    kb_id: str
    doc_id: str
    media_kind: MediaKind
    # MinerU content_list（document）或 VideoResult（av）—— 形状由 media_kind 决定
    content_list: Any
    # 必填（可为空数组）。省略 → 400（RequestValidationError 处理器）；[] → 明确表示「本 doc 没有 chunk」
    chunks: list[IngestChunk]

    # 与 BatchRequest 同一道守卫（理由见 _require_meaningful_kb_id）
    @field_validator("kb_id")
    @classmethod
    def _kb_id_meaningful(cls, v: str) -> str:
        return _require_meaningful_kb_id(v)

    # doc_id 是投影的 scope key，守卫只加在写入侧（理由见 _require_meaningful_doc_id）
    @field_validator("doc_id")
    @classmethod
    def _doc_id_meaningful(cls, v: str) -> str:
        return _require_meaningful_doc_id(v)


class IngestResponse(BaseModel):
    doc_id: str
    span_count: int
    chunk_count: int
    relation_count: int
    degraded_span_count: int


@router.post("/spans:ingest", response_model=IngestResponse)
async def ingest_spans(
    body: IngestRequest, tenant_id: str = Depends(authorize)
) -> IngestResponse:
    """写入入口：单事务全替换，范围校验失败即 400 + 整体回滚。

    路由只做「解析 → 提取 → 写 → 拼响应」，校验规则归 repository.validate_inputs。
    """
    drafts = extract_spans(body.content_list, media_kind=body.media_kind)

    # 容器里还有**提取器没能解释**的内容，却一个 span 都提取不出来：全替换会照样
    # 把三张表清空，旧投影就此消失，而 HTTP 仍是 200 + span_count=0 —— 从响应上
    # 看与「这份文档确实没有 span」无从区分。上游形状漂移（fork 改了 `segments`、
    # 旧版 `{"type":"video"}` 桩被当 av 喂进来）正是这样一类**静默清库**。
    # 状态码不改（改它就是超出 spec 的契约变更），但这个条件必须响亮且可 grep。
    #
    # 判据见 _carries_uninterpreted_content：良构但为空的容器（空 list、
    # `{"chapters": [], "segments": [], "slides": []}`）不在此列 —— 它们提取出
    # 0 个 span 是正确答案，告警只会淹没真信号。
    if not drafts and _carries_uninterpreted_content(
        body.content_list, body.media_kind
    ):
        logger.warning(
            "ingest_extracted_zero_spans_from_nonempty_payload",
            tenant_id=tenant_id,
            kb_id=body.kb_id,
            doc_id=body.doc_id,
            media_kind=body.media_kind,
            payload_type=type(body.content_list).__name__,
            payload_len=len(body.content_list),
        )

    chunks = [
        ChunkInput(
            chunk_index=c.chunk_index,
            content=c.content,
            file_source=c.file_source,
            reference_id=c.reference_id,
            spans=[
                SpanRef(
                    reading_order=s.reading_order,
                    text_start=s.text_start,
                    text_end=s.text_end,
                )
                for s in c.spans
            ],
        )
        for c in body.chunks
    ]

    async with session_scope() as session:
        result = await replace_projection(
            session,
            tenant_id=tenant_id,
            kb_id=body.kb_id,
            doc_id=body.doc_id,
            drafts=drafts,
            chunks=chunks,
            media_kind=body.media_kind,
        )

    return IngestResponse(
        doc_id=body.doc_id,
        span_count=result.span_count,
        chunk_count=result.chunk_count,
        relation_count=result.relation_count,
        degraded_span_count=result.degraded_span_count,
    )
