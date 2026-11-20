"""产物交付面（design §4.2–§4.5）。

- **无前缀 APIRouter + router 级 `Depends(authorize)`**：认证从形状上不可能漏挂。
  standalone 由 `create_app()` 以 `prefix="/delivery"` include；B1 由适配器把本
  router 挂进独立子应用（`jonex_anything_adapter.register_routes`）。
- 四个读口（snapshot / manifest / assets / bundle.tar）**同一存在性口径**：
  本租户有任务行 → 200（在途也 200，`status` 如实）；无任务行但有投影 → 200；
  两者皆无 → 404（与跨租户同形，不泄露存在性）。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.api.deps import authorize
from jonex_anything.infra.db import delivery_read_scope
from jonex_anything.kernel.errors import (
    ExternalServiceError,
    NotFoundError,
    ValidationError,
)
from jonex_anything.service.assets import load_asset_storage
from jonex_anything.service.bundle import (
    assets_manifest,
    build_manifest_payload,
    build_snapshot_payload,
    chunks_jsonl_bytes,
    compute_bundle_sha,
    iter_doc_tar,
)
from jonex_anything.service.tasks import get_latest_task_for_scope
from jonex_anything.storage.models import IngestTask
from jonex_anything.storage.repository import (
    DeliveryChunkRow,
    DocProjectionMeta,
    count_doc_spans,
    fetch_delivery_chunks,
    fetch_doc_projection_meta,
    list_docs_with_chunks,
)

# router 级认证（design §4.1）：新端点从形状上不可能漏挂。
# 端点自身再声明一次 `tenant_id: str = Depends(authorize)` 取**值**；
# FastAPI 对同一依赖做请求内去重 —— authorize 只实际执行一次。
router = APIRouter(dependencies=[Depends(authorize)])


async def _read_snapshot_inputs(
    session: AsyncSession, *, tenant_id: str, kb_id: str, doc_id: str
) -> tuple[IngestTask | None, DocProjectionMeta, list[DeliveryChunkRow], int]:
    """四个读口共用的读段（存在性契约也在这里）。调用方负责在**同一个**
    REPEATABLE READ 事务里读（`delivery_read_scope`）。"""
    task = await get_latest_task_for_scope(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    meta = await fetch_doc_projection_meta(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    if task is None and meta.chunk_count == 0:
        # 与跨租户同形：区分「不存在」与「不归你」会给存在性探针（design §4.2）
        raise NotFoundError("文档不存在", detail={"doc_id": doc_id})
    chunks = (
        await fetch_delivery_chunks(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
        if meta.chunk_count
        else []
    )
    span_count = await count_doc_spans(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
    )
    return task, meta, chunks, span_count


def _asset_list(chunks: list[DeliveryChunkRow]) -> list[dict]:
    """资产清单 + content_type（存储装载不可用时 content_type 记 null，清单照出）。"""
    loaded = load_asset_storage()
    content_type_for = None if loaded is None else loaded[3]
    return assets_manifest(chunks, content_type_for=content_type_for)


@router.get("/docs/{doc_id}")
async def get_doc_snapshot(
    doc_id: str, kb_id: str, tenant_id: str = Depends(authorize)
) -> dict:
    """文档级 chunk 快照（design §4.2）。在途文档也 200，`status` 如实。"""
    async with delivery_read_scope() as session:
        task, meta, chunks, span_count = await _read_snapshot_inputs(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
    assets = _asset_list(chunks)
    return build_snapshot_payload(
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, task=task, meta=meta,
        chunks=chunks, span_count=span_count, assets=assets,
        bundle_sha=compute_bundle_sha(
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, chunks=chunks
        ),
    )


@router.get("/docs/{doc_id}/manifest")
async def get_doc_manifest(
    doc_id: str, kb_id: str, tenant_id: str = Depends(authorize)
) -> dict:
    """轻量比对（design §4.3）：快照去掉 `chunks`，sha 同一口径。"""
    async with delivery_read_scope() as session:
        task, meta, chunks, span_count = await _read_snapshot_inputs(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
    assets = _asset_list(chunks)
    return build_manifest_payload(
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, task=task, meta=meta,
        chunks=chunks, span_count=span_count, assets=assets,
        bundle_sha=compute_bundle_sha(
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, chunks=chunks
        ),
    )


@router.get("/docs/{doc_id}/assets/{image_idx}")
async def get_doc_asset(
    doc_id: str, image_idx: int, kb_id: str, tenant_id: str = Depends(authorize)
):
    """资产字节（design §4.3）：**引擎代理对象存储**，消费方不持存储凭据。"""
    async with delivery_read_scope() as session:
        _task, _meta, chunks, _span_count = await _read_snapshot_inputs(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
    match = next(
        (a for a in assets_manifest(chunks) if a["image_idx"] == image_idx), None
    )
    if match is None:
        # 未富化 / 被 rebuild 洗过 = 正确语义上的「无此资产」，不是服务端错误
        raise NotFoundError("资产不存在", detail={"image_idx": image_idx})

    loaded = load_asset_storage()
    if loaded is None:
        raise ExternalServiceError("对象存储不可用", detail={"image_idx": image_idx})
    storage, build_asset_key, _normalize, content_type = loaded
    key = build_asset_key(tenant_id, kb_id, doc_id, image_idx, match["ext"])
    try:
        raw = await storage.get_bytes(key)
    except Exception as exc:  # noqa: BLE001 —— 底层后端各异（FileNotFound / COS / S3）
        raise ExternalServiceError(
            "资产字节读取失败", detail={"image_idx": image_idx}
        ) from exc
    return Response(content=raw, media_type=content_type(match["ext"]))


@router.get("/docs/{doc_id}/bundle.tar")
async def get_doc_bundle_tar(
    doc_id: str, kb_id: str, tenant_id: str = Depends(authorize)
):
    """全量 tar（design §4.3）：**DB 部分事务内物化**，资产在事务外逐张流式读。

    ⚠ 与单资产端点不同：资产读取失败发生在响应中途 ⇒ 客户端拿到**截断的 tar**
    （既定语义，消费方按不完整 tar 判失败并重试），不是 5xx。
    """
    async with delivery_read_scope() as session:
        task, meta, chunks, span_count = await _read_snapshot_inputs(
            session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id
        )
    assets = _asset_list(chunks)
    manifest = build_manifest_payload(
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, task=task, meta=meta,
        chunks=chunks, span_count=span_count, assets=assets,
        bundle_sha=compute_bundle_sha(
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, chunks=chunks
        ),
    )
    return StreamingResponse(
        iter_doc_tar(
            tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
            manifest_bytes=json.dumps(manifest, ensure_ascii=False).encode("utf-8"),
            chunks_bytes=chunks_jsonl_bytes(chunks),
            assets=assets,
            # 显式传本模块的引用（与 `_asset_list` 同一注入点）：
            # 否则 tar 流会绕过路由模块的 patch / 注入，走 `service.bundle` 内的真装载。
            storage_loader=load_asset_storage,
        ),
        media_type="application/x-tar",
    )


@router.get("/docs")
async def list_docs(
    kb_id: str,
    cursor: str | None = None,
    limit: int = 100,
    tenant_id: str = Depends(authorize),
) -> list[dict]:
    """对账 / 全量重建用的文档列表（design §4.5）。

    ⚠ 无 `since` 过滤、无批量出口 —— 增量对账策略留 M3（design §4.5 / S12）。
    """
    if limit <= 0 or limit > 1000:
        raise ValidationError("limit 必须在 1..1000", detail={"limit": limit})
    async with delivery_read_scope() as session:
        rows = await list_docs_with_chunks(
            session, tenant_id=tenant_id, kb_id=kb_id, cursor=cursor, limit=limit
        )
    return [
        {
            "doc_id": r.doc_id,
            "chunk_count": r.chunk_count,
            "projection_updated_at": r.updated_at.isoformat(),
        }
        for r in rows
    ]
