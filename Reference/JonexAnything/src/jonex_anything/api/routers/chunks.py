"""切片接口。两个写口是内部的（**入库链路不走 `service.rebuild`** —— P1 的 ingest 是
「chunks 必填的全替换」，理由见 `service/ingest.py` 的模块说明；`rebuild_chunks` 在
**生产代码里的唯一调用点**就是本文件的 `POST /chunks:rebuild`）；
`GET /chunks` 是对**平台详情页**的只读口 —— 切片产物只落在引擎库，平台侧读不到，
不补这条读路 P3b 的产出就没人看得见。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, field_validator

from jonex_anything.api.deps import authorize
from jonex_anything.domain.chunk.file_source import parse_file_source
from jonex_anything.domain.modality.targets import (
    captions_by_ordinal,
    collect_targets,
)
from jonex_anything.domain.span.models import MediaKind
from jonex_anything.infra.db import session_scope
from jonex_anything.kernel.errors import FileSourceParseError, ValidationError
from jonex_anything.service.modality import enrich_modality, load_images_from_storage
from jonex_anything.service.rebuild import rebuild_chunks
from jonex_anything.storage.repository import (
    ChunkRecord,
    delete_projection,
    fetch_chunks_by_doc,
    fetch_spans_by_doc,
)

router = APIRouter()


class RebuildRequest(BaseModel):
    kb_id: str
    doc_id: str
    media_kind: MediaKind = "document"
    # A12 confirm 门：投影已含模态块/坏锚点行时，未带本字段的重建一律 409
    # （损失面与解除方式见响应 `error.message`）；True = 调用方已读提示、自担覆盖。
    confirm: bool = False

    @field_validator("kb_id")
    @classmethod
    def _kb_id_meaningful(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("kb_id 不能为空或纯空白")
        return v

    @field_validator("doc_id")
    @classmethod
    def _doc_id_meaningful(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("doc_id 不能为空或纯空白")
        return v


class RebuildResponse(BaseModel):
    doc_id: str
    span_count: int
    chunk_count: int
    relation_count: int
    degraded_span_count: int
    stats: dict
    # 解析质量报告（单元一 DQ-A6）：`QualityReport.to_dict()` 的整份。
    # `None` = 这条路不产报告 / 质检段炸了（best-effort，不影响本次重建的结论）。
    # ⚠ 它**不落库**（本端点没有任务行）：要看这份报告就取本次响应；ingest 任务行上
    # 存的那份是**上一次**入库时的读数，重建之后它是陈旧的。
    quality_report: dict | None


@router.post("/chunks:rebuild", response_model=RebuildResponse)
async def rebuild_chunks_endpoint(
    body: RebuildRequest, tenant_id: str = Depends(authorize)
) -> RebuildResponse:
    """重切一个文档的 chunk 投影。

    投影里已有模态块（或坏锚点行）时，**未带 `confirm: true` 一律 409**（A12
    confirm 门：重切会覆盖富化/资产产物且无法重跑恢复）—— 损失面计数在
    `error.detail`（`asset_chunks` / `aext_chunks` / `unparsable_chunks`）。
    """
    async with session_scope() as session:
        result = await rebuild_chunks(
            session,
            tenant_id=tenant_id,
            kb_id=body.kb_id,
            doc_id=body.doc_id,
            media_kind=body.media_kind,
            confirm=body.confirm,
        )
    return RebuildResponse(
        doc_id=body.doc_id,
        span_count=result.span_count,
        chunk_count=result.chunk_count,
        relation_count=result.relation_count,
        degraded_span_count=result.degraded_span_count,
        stats=vars(result.stats),
        quality_report=(
            result.quality_report.to_dict()
            if result.quality_report is not None
            else None
        ),
    )


class EnrichRequest(BaseModel):
    kb_id: str
    doc_id: str

    # 与 `RebuildRequest` 逐字同款的两个守卫。空串不是「未指定」，而是一个
    # 真实存在、谁都不该用到的作用域 —— 放它进来会读到空投影再写回去、
    # 返回 200，把坏请求伪装成「这份文档确实没有 chunk」
    # （`service/rebuild.py::_require_meaningful_scope` 的注释是同一条）。
    @field_validator("kb_id")
    @classmethod
    def _kb_id_meaningful(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("kb_id 不能为空或纯空白")
        return v

    @field_validator("doc_id")
    @classmethod
    def _doc_id_meaningful(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("doc_id 不能为空或纯空白")
        return v


class EnrichResponse(BaseModel):
    doc_id: str
    written: int
    stats: dict
    # 取图那一段的**四档**（`skipped_no_aext` / `fetch_failed` 是两类不同的失败，
    # `unavailable` 是存储装载失败 —— 三者分开报，见 `ReenrichImages`）。
    # 没有它的话「存储不可达」与「这份文档本来没有模态目标」在响应里都是全零。
    images: dict


@router.post("/chunks:enrich", response_model=EnrichResponse)
async def enrich_endpoint(body: EnrichRequest, tenant_id: str = Depends(authorize)):
    """**重跑富化**：对已入库文档再次生成 content，不重解析。

    定位是**运维/迭代工具**，不是产品功能 —— 本期不开平台侧调用方
    （prompt / 判据 / 模型迭代时用它）。

    **刻意不看 `modality_enrich` 总闸**（评审已定口径）：那道闸管的是 ingest 管线的
    **自动**富化；本端点是**显式运维动作** —— 运维恰恰会在「总闸关着」时用它补数据。
    不看的代价是「误触发一次 VLM 调用」，看的代价是「最需要它的时候它拒绝干活」。

    ⚠️ **被 `/chunks:rebuild` 洗过的文档，本端点会整批空转**：重建按 `parsed_spans` 重新生成
    `content` 与 `file_source`，会把资产上传段补上的 `aext` 锚点**一并抹掉**
    （见 `service/rebuild.py` 的 `rebuild_chunks` docstring）。而本端点**只能靠锚点取图**
    ⇒ 所有目标落 `skipped_no_aext`、`written: 0`（实测 306 个 image/chart 目标全空转）。
    ⇒ 此时**恢复只能重新入库**（走 ingest 管线：投影 → 资产上传 → 富化）。
    """
    async with session_scope() as session:
        records = await fetch_chunks_by_doc(
            session, tenant_id=tenant_id, kb_id=body.kb_id, doc_id=body.doc_id
        )
        targets = collect_targets(records)
        outcome = await load_images_from_storage(
            tenant_id=tenant_id, kb_id=body.kb_id, doc_id=body.doc_id, targets=targets
        )
        # 图注取自 **span**（`parsed_spans.text` = P2 存的 MinerU 图注字段），
        # 不是取自 chunk 的占位正文：后者在**已富化**的文档上就是**上一轮的 VLM 输出**
        # （`parsed_chunks.content` 被原地替换过），当图注喂回去等于把旧结论当新读出结果。
        # `fetch_spans_by_doc` 只在这一条重跑路径上有必要 —— ingest 路径在富化之前跑，
        # 那时的占位正文**就是**真图注，走回落即可，所以它不传这个参数。
        captions = captions_by_ordinal(
            await fetch_spans_by_doc(
                session, tenant_id=tenant_id, kb_id=body.kb_id, doc_id=body.doc_id
            )
        )
        stats = await enrich_modality(
            session, tenant_id=tenant_id, kb_id=body.kb_id, doc_id=body.doc_id,
            images_by_ordinal=outcome.images, img_paths_by_ordinal={},
            captions_by_ordinal=captions,
        )
    return EnrichResponse(
        doc_id=body.doc_id,
        written=stats.written,
        stats=vars(stats),
        images={
            "images_fetched": len(outcome.images),
            "skipped_no_aext": outcome.skipped_no_aext,
            "fetch_failed": outcome.fetch_failed,
            "unavailable": outcome.unavailable,
        },
    )


class ChunkOut(BaseModel):
    """详情页要看的**一行** chunk。

    前三列是投影里的原始值；后十列由 `file_source` 锚点解出，**键名对齐平台详情页
    既有那套**（`capabilities/knowledge_base/services/document_service.py` 的
    `get_document_chunks`）—— 名字对不上，前端就用不上，白读一趟。
    """

    chunk_index: int
    content: str
    file_source: str
    page_no: int | None = None
    char_start: int | None = None
    char_end: int | None = None
    chunk_type: str | None = None
    table_sig: str | None = None
    table_cols: str | None = None
    row_start: int | None = None
    row_end: int | None = None
    # 这两列是**旧路径没有的**（平台侧 `get_document_chunks` 不透出它们），也正是
    # 「详情页看不到图片锚点」的直接原因：平台拼 `asset_url` / 原文图片入口要用
    # `image_idx`，扩展名要用 `aext`。
    image_idx: int | None = None
    asset_ext: str | None = None


class ChunksResponse(BaseModel):
    doc_id: str
    total: int
    chunks: list[ChunkOut]


def _to_out(record: ChunkRecord) -> ChunkOut:
    """一行投影 → 响应项。**锚点解不开时不抛**，只填三列原始值。

    坏锚点不该让整个读取失败：详情页宁可少几个定位字段，也要把正文显示出来。
    这位解析者（`domain/chunk/file_source.py`）对未知键是**抛错**的，比平台侧那份
    宽松的实现严格 —— 而锚点串是**历史数据**，谁都能写进一个我们不认识的键。
    """
    out = ChunkOut(
        chunk_index=record.chunk_index,
        content=record.content,
        file_source=record.file_source,
    )
    try:
        params = parse_file_source(record.file_source).params
    except FileSourceParseError:
        return out
    # 锚点侧键名 → 响应键名，两边**只有这里**一处映射（读取侧键名表 `_KEY_TO_PARAM`
    # 已经是权威，这里不再重复它：直接用它的形参名）
    out.page_no = params.get("page")
    out.char_start = params.get("cstart")
    out.char_end = params.get("cend")
    out.chunk_type = params.get("ctype")
    out.table_sig = params.get("table_sig")
    out.table_cols = params.get("table_cols")
    out.row_start = params.get("row_start")
    out.row_end = params.get("row_end")
    out.image_idx = params.get("image_idx")
    out.asset_ext = params.get("aext")
    return out


@router.delete("/chunks")
async def delete_chunks_endpoint(
    kb_id: str,
    doc_id: str,
    tenant_id: str = Depends(authorize),
) -> dict:
    """删除单文档的 chunk/span 投影（平台归档、删除、销毁文档时调用）。

    存在的理由：投影只在**引擎库**，平台侧删完文档行也碰不到它 ——
    不提供这个口，归档/销毁后的切片仍能被 `GET /chunks` 读到（检索不可达，
    但详情页/API 仍可见），正是已知的残留债。

    - 只删 `(tenant, kb, doc)` 三元组，**幂等**：本来没有投影就返回全 0；
    - **不删 ingest 任务行**（历史与质量观测载体，不是检索数据）；
    - 空白作用域在开事务前 400，坏参数不换来一次会话。
    """
    kb = kb_id.strip()
    doc = doc_id.strip()
    if not kb:
        raise ValidationError("kb_id 不能为空或纯空白")
    if not doc:
        raise ValidationError("doc_id 不能为空或纯空白")
    async with session_scope() as session:
        counts = await delete_projection(
            session, tenant_id=tenant_id, kb_id=kb, doc_id=doc,
        )
    return {"doc_id": doc, "deleted": counts}


@router.get("/chunks", response_model=ChunksResponse)
async def list_chunks_endpoint(
    kb_id: str,
    doc_id: str,
    limit: int = 200,
    offset: int = 0,
    tenant_id: str = Depends(authorize),
) -> ChunksResponse:
    """按 `(tenant, kb, doc)` 列出 chunk 投影。**纯读，不写。**

    存在的理由：`parsed_chunks` 只在**引擎库**，平台侧对它零命中（全仓 `capabilities/` /
    `api_gateway/` / `jonex_core/` 都没有读口），详情页的 chunk 列表走 LightRAG、
    对新链路文档必然为空（spec §5.10）。

    ⚠ **不传 `limit` 不是全量**：实测有 2128 chunk 的文档，全量回包几 MB ——
    默认封顶 200，上限 1000。校验放在开事务**之前**：坏 `limit` 不该换来一次
    会话与一次全表扫描（查完再丢掉，正是这道闸要拦的浪费）。
    """
    if limit <= 0 or limit > 1000:
        raise ValidationError("limit 必须在 1..1000", detail={"limit": limit})
    # 负 `offset` **不是**「从头开始」：Python 切片把它按**从尾部数**解释 —— 实测
    # 3 条 chunk 的文档上 `offset=-1` 静默回最后一条、`-2` 回最后两条，205 条的文档上
    # 又变成空页（`rows[-1:199]`）。两种都不报错，调用方拿到的「页」是自己的 bug
    # 伪装成的合法结果 —— 比直接报错难查得多，故与 `limit` 同层拦下。
    if offset < 0:
        raise ValidationError("offset 不能为负", detail={"offset": offset})
    async with session_scope() as session:
        rows = await fetch_chunks_by_doc(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
    page = rows[offset : offset + limit]
    # `total` 是**全量**计数而不是本页条数：分页的调用方靠它渲染总页数，
    # 而这一列一旦写成 `len(page)`，第一页照样对、翻到第二页就少一半。
    return ChunksResponse(
        doc_id=doc_id, total=len(rows), chunks=[_to_out(r) for r in page]
    )
