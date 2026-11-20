"""写回通道的服务层（spec §5.4 / D8）。

**P3a 里它没有调用方** —— 首个调用方是 P3b 的模态内容生成。本文件在 P3a 的全部
价值是**把契约钉死**：`update_chunk_contents` 的七条契约由
`tests/test_service_enrich.py` 逐条守护（与 `storage/repository.py` 的说明同一份）：

1. 只改 `content` / `file_source` / `reference_id` 三列 —— 恒不增删行、不动
   `chunk_index`、不碰 `parsed_chunk_spans`；
2. `chunk_index` 有一个不存在 ⇒ **整批失败**，不静默跳过；
3. 锚点改动一律经 `build_file_source`（240 字节降级链不可绕过）；
4. document-scoped advisory lock **早于**写入（与全替换路径互斥）；
5. 锚点串解不开（`FileSourceParseError`）⇒ 跳过该行补丁 + 原串不动 + content
   照改 + 计数 + 告警；**软失败通道只接这一种** —— 补丁键名写错是调用方代码 bug，
   抛普通 `ValidationError` 原样冒出去；
6. `reference_id` > 16 / 作用域三列 > 64 ⇒ **校验期** 400；
7. 带偏移的行**禁改 `content`**（偏移会静默失效，要改正文走 `rebuild_chunks`）。
"""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from jonex_anything.kernel.errors import ValidationError
from jonex_anything.storage.repository import (
    ChunkContentUpdate,
    UpdateResult,
    update_chunk_contents,
)


async def enrich_chunks(
    session: AsyncSession,
    *,
    tenant_id: str,
    kb_id: str,
    doc_id: str,
    updates: Sequence[ChunkContentUpdate],
) -> UpdateResult:
    """原地富化一个文档的若干 chunk。调用方负责提交事务（`session_scope` 会提交）。

    作用域守卫与 `rebuild_chunks._require_meaningful_scope` 同口径：空串不是
    「未指定」，而是一个真实存在、谁都不该用到的作用域 —— 放它进来会读到空投影
    再写回去，返回 200（坏请求伪装成「这份文档确实没有 chunk」）。
    """
    for name, value in (("tenant_id", tenant_id), ("kb_id", kb_id), ("doc_id", doc_id)):
        if not value.strip():
            raise ValidationError(f"{name} 不能为空或纯空白", detail={"field": name})

    return await update_chunk_contents(
        session, tenant_id=tenant_id, kb_id=kb_id, doc_id=doc_id, updates=updates
    )
