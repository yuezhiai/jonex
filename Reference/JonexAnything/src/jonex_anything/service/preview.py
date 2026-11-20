"""预览段（双路提案 §5 落地清单 4）：渲染腿的 `_converted` PDF → 平台存储 `preview.pdf`。

**这就是「查看器承诺的另一半」**：KB 侧 `document_service.get_raw_location` 读
`build_preview_key(tenant_id, kb_id, doc_id)`（`{COS_KEY_PREFIX:-jonex}/kb/{t}/{kb}/{doc}/preview.pdf`），
缺失才回退原始文件 —— 键名/键位**必须与它逐字一致**，错一处就是「查看器永远只看得到
原始文件」的静默降级（没有任何一处会报错）。

`jonex_core` 导入走**函数内 best-effort**（与 `service/assets.py` 同一条 D10 纪律）：
模块级 import 会让独立 compose / 裸跑在 import 期就炸。语义也与资产段同档：
**增强**，单次失败只记日志、不改任务结论（编排层另有 try/except 兜底）。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import structlog

logger = structlog.get_logger(__name__)

# 装载点：返回 `(storage, build_preview_key)` 或 `None`（平台不可用）。
# 公开名 —— 它是 `upload_preview_pdf` 的注入点，测试与编排层一起用。
PreviewStorageLoader = Callable[[], "tuple | None"]


def load_preview_storage():
    """**best-effort** 取平台对象存储与 preview 键构造器（D10）。

    `None` = 任一步不可用（调用方整体跳过）；**不用模块级 import**（见模块 docstring）。
    """
    try:
        from jonex_core.common.object_storage import (  # noqa: PLC0415
            build_preview_key,
            get_object_storage,
        )

        return get_object_storage(), build_preview_key
    except Exception as exc:  # noqa: BLE001 —— 见模块 docstring：best-effort
        logger.warning("preview_storage_unavailable", error=str(exc))
        return None


@dataclass(frozen=True)
class PreviewCounts:
    uploaded: int = 0
    unavailable: bool = False
    failed: int = 0


async def upload_preview_pdf(
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    pdf_bytes: bytes,
    storage_loader: PreviewStorageLoader = load_preview_storage,
) -> PreviewCounts:
    """写一份 preview.pdf。**任何失败都不抛**（增强不带崩 ingest）。

    空字节提前收工、**不碰装载点**：与资产段同一条纪律 —— 那是「这份产物没有
    转换 PDF」的正常态，不该被装载失败盖成「平台不可用」。
    """
    if not pdf_bytes:
        return PreviewCounts()
    # 装载点也在 try 内：自定义 loader 抛错（不是返回 None）同样收口成 failed ——
    # docstring 的「任何失败都不抛」要成真，直连调用方的契约才是真诚的。
    try:
        loaded = storage_loader()
        if loaded is None:
            return PreviewCounts(unavailable=True)
        storage, build_preview_key = loaded
        key = build_preview_key(tenant_id, kb_id, doc_id)
        await storage.put_bytes(key, pdf_bytes, content_type="application/pdf")
    except Exception as exc:  # noqa: BLE001 —— 单次失败不使 ingest 失败
        logger.warning("preview_upload_failed", tenant_id=tenant_id, kb_id=kb_id,
                       doc_id=doc_id, error=str(exc))
        return PreviewCounts(failed=1)
    logger.info("preview_uploaded", tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id,
                bytes=len(pdf_bytes))
    return PreviewCounts(uploaded=1)
