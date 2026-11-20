"""[jonex] 解析质量报告读侧（单元二 C2/D1）。

权威副本在引擎任务行（`jonex_anything.ingest_tasks.quality_report`），平台
**不落副本表**：报告描述的是「某一次解析产物」，复制一份只会引入同步与陈旧
两类问题。本模块只做两件事：经能力协议取报告、给 md 证据签短时 URL。

⚠ md 键**必须**用平台同一个 `build_parse_md_key` 重建（跨仓字符串契约）；
引擎报告里的 `md.key` 与它不一致 ⇒ **不签**（证据链断裂时要显形，不要给一个
取不到对象的链接）。
"""
from __future__ import annotations

import logging
from typing import Any

from jonex_core.capability.atomic.jonex_anything.client import (
    get_jonex_anything_client,
)
from jonex_core.common.object_storage import build_parse_md_key, get_object_storage

logger = logging.getLogger(__name__)

# 证据链接的寿命与原文查看同档：够用户点开一次，不把对象永久暴露。
_MD_URL_TTL_SECONDS = 300


async def fetch_document_quality_report(
    *, tenant_id: str, knowledge_base_id: str, document_id: str,
) -> dict[str, Any]:
    """返回 `{supported, document_id, task_id, status, report, md_url}`。

    调用方（`DocumentService`）**只对 jxa 链文档**调本函数；非 jxa 文档的
    `supported=False` 在那一层给出，不在这里猜测后端。

    `report` 原样带出三态：`None` = 没跑 / 该路径不产报告；`{}` = 跑过零。
    """
    result = await get_jonex_anything_client().get_quality_report(
        document_id=document_id,
        knowledge_base_id=knowledge_base_id,
        tenant_id=tenant_id,
    )
    report = result.get("quality_report")

    md_url = None
    md = report.get("md") if isinstance(report, dict) else None
    if isinstance(md, dict) and md.get("key"):
        expected = build_parse_md_key(tenant_id, knowledge_base_id, document_id)
        if md["key"] != expected:
            # 跨仓键构造漂移：报告声称的证据不在平台约定的位置。不签 URL ——
            # 宁可没有链接，也不给一个必然 404 的链接（并留日志供排查）。
            logger.warning(
                "quality_report.md_key_drift doc=%s expected=%s actual=%s",
                document_id, expected, md["key"],
            )
        else:
            storage = get_object_storage()
            md_url = await storage.presigned_url(
                expected, tenant_id, expires=_MD_URL_TTL_SECONDS,
            )

    return {
        "supported": True,
        "document_id": document_id,
        "task_id": result.get("task_id"),
        "status": result.get("status"),
        "report": report,
        "md_url": md_url,
    }


async def fetch_document_quality_reports(
    *, tenant_id: str, knowledge_base_id: str, document_ids: list[str],
) -> dict[str, dict[str, Any]]:
    """批量版读口：返回 `{doc_id: 引擎报告}`。

    **列表页只要档位**，不在这里签 md URL（签 N 份 URL 是白付的签名成本）。
    未知 / 跨作用域文档不出现在返回 dict 里 —— 与引擎口径一致。
    """
    result = await get_jonex_anything_client().get_quality_reports(
        document_ids=list(document_ids),
        knowledge_base_id=knowledge_base_id,
        tenant_id=tenant_id,
    )
    return result if isinstance(result, dict) else {}
