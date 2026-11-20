# jonex_core/capability/atomic/ontology_compile/chunk_source.py
# -*- coding: utf-8 -*-
"""[jonex] chunk 自取（P2）：经 Sidecar 调 jxa `list_chunks` **一次拉全量** + 锚校验。

设计 §4.5 第 ① 步：编译服务在**执行时**自取 chunk（jxa 库即权威副本）。

⚠️ 调用点只有一个：`ontology_compile/worker.py` 的 `_ensure_engine_chunks` —— 容器任务的
`engine_chunks` 没随任务带来时（`mode=ingest_extract`，即 jxa 链）才走这里；
`mode=extract_only` 与「调用方已带 chunks」两种情形都**不调本函数**（见该方法 docstring）。
空返回**不是**「没事」：调用方必须响亮失败（本函数只负责取，不替调用方裁决空）。

⚠️ **必须一次全量、不分页**（2026-10-16 实测）：`list_chunks` 只有 `limit`（截断，引擎侧闸 1..1000）
**没有 offset** —— 分页会每页返回同样的前 N 条（静默错）。设计 §8 风险 2 点名的「不封顶」代价
本阶段**接受现状**；要优化须先给 jxa 侧加游标。
"""
from __future__ import annotations

import logging

from jonex_core.capability.atomic.jonex_anything.client import get_jonex_anything_client

logger = logging.getLogger(__name__)


class ChunkAnchorMismatch(Exception):
    """返回的 doc_id 与请求不符 —— 错锚会静默读到别的文档的 chunk，必须响亮失败。"""


def _get_client():
    """独立成函数，便于测试 patch（也避免 import 期就去读 capability_runtime）。"""
    return get_jonex_anything_client()


async def fetch_chunks(*, document_id: str, knowledge_base_id: str, tenant_id: str) -> list[dict]:
    """拉取文档的**全量** chunk（三键：chunk_index / content / file_source）。

    ⚠️ **一次全量，不分页**（2026-10-16 实测确证）：`list_chunks` 只有 `limit`（截断，引擎侧闸 1..1000）
    **没有 offset** —— 分页会每页返回同样的前 N 条。设计 §8 风险 2 点名的「`list_chunks` 不封顶」
    在本阶段**接受现状**（大文档数千 chunk 的内存/时延代价）；要优化须先给 jxa 侧加游标。
    """
    cli = _get_client()
    page = await cli.list_chunks(
        document_id=document_id, knowledge_base_id=knowledge_base_id,
        tenant_id=tenant_id, limit=None,          # None = 不封顶
    )
    out = list((page or {}).get("chunks") or [])
    anchor = (page or {}).get("doc_id")
    if anchor and anchor != document_id:
        raise ChunkAnchorMismatch(f"chunk 锚不符：请求 doc={document_id}，返回 doc={anchor}")
    logger.info("chunk 自取完成 doc=%s count=%d", document_id, len(out))
    return out
