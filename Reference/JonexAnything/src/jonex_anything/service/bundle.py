"""doc-bundle 组装：交付载荷 / `bundle_sha` / manifest / 资产清单 / tar 流（design §4.3/§4.4）。

**单一事实来源**：快照响应、manifest、`bundle_sha` 三者都从本模块的
`chunk_to_payload` / `build_*_payload` 出 —— 字段集与 sha 输入因此不可能漂。
"""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Any

from jonex_anything.domain.media import media_kind_for_delivery
from jonex_anything.kernel.errors import ExternalServiceError
from jonex_anything.service.assets import load_asset_storage
from jonex_anything.storage.models import IngestTask
from jonex_anything.storage.repository import DeliveryChunkRow, DocProjectionMeta

SCHEMA_VER = 1

# 交付面「资产」= 锚点里 ctype 属于这两类的 chunk（design §4.3「资产清单来源」）。
_ASSET_CTYPES = frozenset({"image", "chart"})


def _canonical_bytes(payload: Any) -> bytes:
    """确定性序列化（design §4.4 写死的规范形，消费方据此复算 sha）。"""
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def chunk_to_payload(row: DeliveryChunkRow) -> dict:
    """一行 chunk → 交付载荷（快照 chunks[] 与 sha 输入**共用**这一个形状）。"""
    return {
        "chunk_index": row.chunk_index,
        "content": row.content,
        "file_source": row.file_source,
        "reference_id": row.reference_id,
        "spans": [
            {
                "ordinal": s.ordinal,
                "text_start": s.text_start,
                "text_end": s.text_end,
                "content_index": s.content_index,
                "reading_order": s.reading_order,
                "span_type": s.span_type,
                "page_idx": s.page_idx,
                "bbox": s.bbox,
            }
            for s in row.spans
        ],
    }


def chunks_payload(chunks: list[DeliveryChunkRow]) -> list[dict]:
    return [chunk_to_payload(c) for c in chunks]


def compute_bundle_sha(
    *, tenant_id: str, kb_id: str, doc_id: str, chunks: list[DeliveryChunkRow]
) -> str:
    """内容寻址指纹（design §4.4）：`schema_ver` + 作用域三元组 + 快照同形 chunks[]。

    字段集与快照 payload **一致**（含 `reference_id`）；不含 `span_id` / 时间戳 /
    `content_generation`。数字按 Python `repr`（同库同驱动下确定）。

    规范形要求「按 `chunk_index` 升序」—— 这里**防御性重排**，调用方给的顺序
    不参与指纹（对已排序输入 sha 不变；与读口 `fetch_delivery_chunks` 同口径）。
    """
    chunks = sorted(chunks, key=lambda c: c.chunk_index)
    obj = {
        "schema_ver": SCHEMA_VER,
        "scope": [tenant_id, kb_id, doc_id],
        "chunks": chunks_payload(chunks),
    }
    return hashlib.sha256(_canonical_bytes(obj)).hexdigest()


def doc_payload(
    *, tenant_id: str, kb_id: str, doc_id: str, task: IngestTask | None
) -> dict:
    """manifest / snapshot 的 `doc` 块。

    ⚠ `created_at` / `updated_at` 是**任务行时间**（可空），与投影时间
    （`projection_updated_at`）不是一回事 —— rev2 特意拆名（design §4.3）。
    """
    return {
        "tenant_id": tenant_id,
        "kb_id": kb_id,
        "doc_id": doc_id,
        "file_name": None if task is None else task.file_name,
        "preset": None if task is None else task.preset,
        "status": None if task is None else task.status,
        "created_at": _iso(None if task is None else task.created_at),
        "updated_at": _iso(None if task is None else task.updated_at),
        # `media_kind` 是**推断值**（design §4.3，落库出本期 Q4）：后缀表已收敛到
        # `domain/media.py` 单源（2026-10-12 A11）—— 与摄取路径的判定同表，
        # 交付面自抄一份就是「改一处漏一处」的静默分叉。
        "media_kind": media_kind_for_delivery(None if task is None else task.file_name),
    }


def assets_manifest(
    chunks: list[DeliveryChunkRow],
    *,
    content_type_for: Callable[[str | None], str] | None = None,
) -> list[dict]:
    """扫描锚点聚合资产清单（design §4.3）：`ctype ∈ {image, chart}` 且带 `aext`。

    **不列对象存储目录** —— `aext` 是「上传成功」的唯一证据。锚点解不开的 chunk
    跳过（坏锚点不该让整份清单失败，与 `GET /chunks` 同款）。
    """
    from jonex_anything.domain.chunk.file_source import parse_file_source
    from jonex_anything.kernel.errors import FileSourceParseError

    seen: dict[int, str] = {}
    for chunk in chunks:
        try:
            params = parse_file_source(chunk.file_source).params
        except FileSourceParseError:
            continue
        if params.get("ctype") not in _ASSET_CTYPES:
            continue
        ext, idx = params.get("aext"), params.get("image_idx")
        if not ext or idx is None or idx in seen:
            continue
        seen[idx] = ext
    return [
        {
            "image_idx": idx,
            "ext": seen[idx],
            "content_type": None if content_type_for is None else content_type_for(seen[idx]),
        }
        for idx in sorted(seen)
    ]


def build_snapshot_payload(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    task: IngestTask | None,
    meta: DocProjectionMeta,
    chunks: list[DeliveryChunkRow],
    span_count: int,
    assets: list[dict],
    bundle_sha: str,
) -> dict:
    return {
        "schema_ver": SCHEMA_VER,
        "doc": doc_payload(tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, task=task),
        "projection_updated_at": _iso(meta.updated_at),
        "version": {
            "content_generation": None if task is None else task.content_generation,
            "bundle_sha": bundle_sha,
        },
        "counts": {"chunks": len(chunks), "spans": span_count, "assets": len(assets)},
        "chunks": chunks_payload(chunks),
        "assets": assets,
    }


def build_manifest_payload(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    task: IngestTask | None,
    meta: DocProjectionMeta,
    chunks: list[DeliveryChunkRow],
    span_count: int,
    assets: list[dict],
    bundle_sha: str,
) -> dict:
    """manifest = 快照**去掉 chunks[]**（同一组装路径 ⇒ 两边的 sha/版本不可能漂）。"""
    payload = build_snapshot_payload(
        tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, task=task, meta=meta,
        chunks=chunks, span_count=span_count, assets=assets, bundle_sha=bundle_sha,
    )
    payload.pop("chunks")
    return payload


def chunks_jsonl_bytes(chunks: list[DeliveryChunkRow]) -> bytes:
    lines = [
        json.dumps(chunk_to_payload(c), ensure_ascii=False, separators=(",", ":"))
        for c in chunks
    ]
    return (("\n".join(lines) + "\n") if lines else "").encode("utf-8")


class _BufferWriter:
    """给 `tarfile` 当 fileobj：写出的字节先攒着，由调用方 `.drain()` 取走转 yield。"""

    def __init__(self) -> None:
        self._buf = bytearray()

    def write(self, data: bytes) -> int:
        self._buf += data
        return len(data)

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        out = bytes(self._buf)
        self._buf.clear()
        return out


def _tar_addfile(tf: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=name)
    info.size = len(data)
    # 固定 mtime：tar 头里不许出现「本次打包时刻」这类非确定字段
    info.mtime = 0
    tf.addfile(info, io.BytesIO(data))


async def iter_doc_tar(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    manifest_bytes: bytes,
    chunks_bytes: bytes,
    assets: list[dict],
    storage_loader: Callable[[], Any] = load_asset_storage,
) -> AsyncIterator[bytes]:
    """tar 流：`manifest.json` + `chunks.jsonl` + `assets/img_{idx}.{ext}`（design §4.3）。

    **DB 部分由调用方在事务内物化好传入**（本生成器不碰会话）；资产字节在这里
    逐张读（事务外）。资产读取失败发生在响应中途 ⇒ 客户端拿到**截断的 tar** ——
    这是既定语义（消费方按不完整 tar 判失败并重试），不是 5xx。

    **存储是惰性装载**：`assets=[]` 时一次都不碰 `storage_loader`（无资产就没有
    存储可读，装载只会白烧一次平台探测；装载点本身 best-effort 且可能记告警）。
    """
    buf = _BufferWriter()
    tf = tarfile.open(fileobj=buf, mode="w|")
    _tar_addfile(tf, "manifest.json", manifest_bytes)
    yield buf.drain()
    _tar_addfile(tf, "chunks.jsonl", chunks_bytes)
    yield buf.drain()

    loaded = storage_loader() if assets else None
    for asset in assets:
        if loaded is None:
            raise ExternalServiceError(
                "对象存储不可用，无法打包资产", detail={"image_idx": asset["image_idx"]}
            )
        storage, build_asset_key, _normalize, _content_type = loaded
        key = build_asset_key(tenant_id, kb_id, doc_id, asset["image_idx"], asset["ext"])
        raw = await storage.get_bytes(key)
        _tar_addfile(tf, f"assets/img_{asset['image_idx']}.{asset['ext']}", raw)
        yield buf.drain()

    tf.close()
    yield buf.drain()
