"""[jonex] A18：jxa 引擎 chunk 全量读口（平台侧共享读函数）。

`task_runner` compile 步与 `reconciliation` 对账重抽提交点**共用本实现**
（spec 2026-10-10-jonex-anything-consume-integration-design.md §4.5：禁止两份实现）。
读口协议 = `RemoteJonexAnythingClient.list_chunks`（limit 缺省不截断）→ Sidecar
/invoke → 容器内 adapter（Q3 已销账：读口已是能力协议）。

两个语义包装（同一个客户端的唯一调用点）：
- `fetch_engine_chunks`：纯读、容忍空（详情页用）；
- `read_all_engine_chunks`：非空读——空 ⇒ `ResourceNotFoundError`（任务面用；
  调用侧据此走「读空护栏」N4，与传输类异常区分：空 = 引擎确无产物 = 非瞬态）。
"""
from __future__ import annotations

from typing import Any

from jonex_core.capability.atomic.jonex_anything.client import get_jonex_anything_client
from jonex_core.common.exceptions import ResourceNotFoundError


async def fetch_engine_chunks(
    *, tenant_id: str, knowledge_base_id: str, document_id: str,
) -> list[dict[str, Any]]:
    """读 jxa 引擎 chunk 全量；空容忍（返回 []）。非 dict 条目滤除。"""
    result = await get_jonex_anything_client().list_chunks(
        document_id=document_id,
        knowledge_base_id=knowledge_base_id,
        tenant_id=tenant_id,
    )
    return [c for c in ((result or {}).get("chunks") or []) if isinstance(c, dict)]


async def read_all_engine_chunks(
    *, tenant_id: str, knowledge_base_id: str, document_id: str,
) -> list[dict[str, Any]]:
    """读 jxa 引擎 chunk 全量；**空 ⇒ 抛 `ResourceNotFoundError`**。

    空 = 引擎确无 chunk 产物（重传前恒空——「reparse 不刷新引擎投影」）：
    绝不让缺片进本体抽取；调用侧把**读空**与**读失败**分流（前者计护栏连击，
    后者按既有 revert 形制下轮重来）。
    """
    chunks = await fetch_engine_chunks(
        tenant_id=tenant_id, knowledge_base_id=knowledge_base_id, document_id=document_id,
    )
    if not chunks:
        raise ResourceNotFoundError(
            message=f"引擎无 chunk 产物（document_id={document_id}），需重传或修复引擎投影",
            details={"document_id": document_id, "knowledge_base_id": knowledge_base_id},
        )
    return chunks
