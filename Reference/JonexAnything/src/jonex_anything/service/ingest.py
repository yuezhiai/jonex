"""首次入库的投影入口：一次写入（spec §5.3 / D4）。

**为什么不用 `rebuild_chunks`**：P1 的 ingest 是「chunks 必填的全替换」，P2 的
rebuild 是「读库 → 切片 → 连 spans 重提交」。编排手里本来就有内存里的 drafts，
走 rebuild 要先写库再读回来 —— **两次全表 DELETE + INSERT**。本入口把两件事
合成一趟：`build_chunks` 后直接 `replace_projection(drafts, chunks)`。

`rebuild_chunks` 仍然存在且被调用（「不重解析的重切片」场景：改预算、改规则后
重算既有投影）。⚠️ **但那条场景正是会踩雷的那一个**：重建会覆盖富化（P3）写入的
`content`、并抹掉资产段补上的 `aext` 锚点（机制与实测见 `service/rebuild.py` 的
`rebuild_chunks` docstring）⇒ 对**已富化**的文档动手之前先读那一段。
两者的**等价性**由 `tests/test_service_ingest.py` 钉住 ——
没有那条用例，两条路径会静默漂移。

> `SpanRecord` **没有 `span_id` 字段**（`domain/span/models.py`）：`span_id` 是
> `replace_projection` 内部 flush 之后才生成的，切片层从头到尾见不到它。
> 因此 `drafts_to_records` 是一次纯字段搬运，没有占位值。
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.domain.chunk.chunker import build_chunks
from jonex_anything.domain.chunk.models import ChunkStats
from jonex_anything.domain.span.models import MediaKind, SpanDraft, SpanRecord
from jonex_anything.infra.settings import Settings
from jonex_anything.kernel.errors import ValidationError
from jonex_anything.service.semantic_scoring import (
    prepare_semantic_provider,
    record_semantic_counters,
    union_with_structural,
)
from jonex_anything.storage.repository import (
    ChunkInput,
    ReplaceResult,
    replace_projection,
)


def drafts_to_records(drafts: Sequence[SpanDraft]) -> list[SpanRecord]:
    """`SpanDraft` → `SpanRecord`，逐字段、无变换。"""
    return [
        SpanRecord(
            content_index=d.content_index,
            reading_order=d.reading_order,
            span_type=d.span_type,
            page_idx=d.page_idx,
            bbox=list(d.bbox),
            time_start=d.time_start,
            time_end=d.time_end,
            text=d.text,
            caption=d.caption,
            footnote=d.footnote,
            list_items=d.list_items,
            text_level=d.text_level,
        )
        for d in drafts
    ]


async def ingest_projection(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    drafts: Sequence[SpanDraft],
    media_kind: MediaKind = "document",
    settings: Settings | None = None,
) -> tuple[ReplaceResult, ChunkStats, list[ChunkInput]]:
    """提取产物 → 切片 → **单事务一次写入**三张表。调用方负责提交事务。

    三行的顺序是**契约**（乙阶段 T5）：前置步（要网络）→ `build_chunks`（纯函数，
    只接前置步的**结果**，见补白 B1）→ 记计数。计数必须记在 `build_chunks`
    **返回的**那份 stats 上：前置步里还有一道「打包那一刻」的判定
    （`SemanticProvider.discarded`），只有跑完打包才知道它有没有响。

    返回 `(result, stats, chunks)` —— `chunks` 是 `build_chunks` 那一份**本体**
    （不是从库里读回来的）。为什么要带出来：切块侧质量指标（单元一 DQ-A4）要吃
    `ChunkInput` 的两个**内存契约**字段 —— `ChunkView` 的 `source_refs` 来自
    `SpanRef.source_start/source_end`，而这两列**不落库**（`parsed_chunk_spans` 里
    只有 `text_start/text_end`）⇒ 库里读回来的行重建不出这些指标。也**不许**调用方
    自己再跑一次 `build_chunks`：那会多一次语义档前置步，且报告描述的是**另一份**
    chunk（切片器产物只有这一份是真的）。
    """
    for name, value in (("tenant_id", tenant_id), ("kb_id", kb_id), ("doc_id", doc_id)):
        if not value.strip():
            raise ValidationError(f"{name} 不能为空或纯空白", detail={"field": name})

    # 只搬一次：前置步与切片必须看到**同一批** `SpanRecord`（写成两次内联调用
    # 也等价，但那样两处会各搬一遍，将来任一处漏字段就静默分叉）。
    records = drafts_to_records(drafts)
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
        drafts=list(drafts),
        chunks=chunks,
        media_kind=media_kind,
    )
    return result, stats, chunks
