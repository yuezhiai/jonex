# -*- coding: utf-8 -*-
"""[jonex] 阶段 0B：可信小表的临时轻量问表服务。

只服务 ``structured_enabled=false`` 的知识库：从原文件读 ``TableDocument``
→ 规则硬路由 → LLM 生成受限计划 → 确定性执行。**不写任何派生数据**
（不建 semantic、不写图谱、不写 TBox、不落资产表），回答完全由原文件
与本次查询计划决定。

边界：
- 文件只支持 ``.xlsx`` / ``.csv``，且必须通过 TableReader 的 ``verified``；
- 下载大小受 ``TABLE_LIGHT_QUERY_MAX_BYTES``（默认 50MB）限制；
- 执行失败返回 ``table_not_answerable``，调用方**不得**回退到 RAG 行块
  自由计算（方案 §4.3）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

from jonex_core.capability.atomic.rag.table_plan import generate_table_plan
from jonex_core.capability.atomic.rag.table_query import (
    TABLE_NOT_ANSWERABLE,
    query_table,
)
from jonex_core.capability.atomic.rag.table_reader import (
    FIDELITY_VERIFIED,
    TableDocument,
    read_table_documents_from_bytes,
)
from jonex_core.common.database import get_db_session
from jonex_core.common.object_storage import get_object_storage_for
from jonex_core.common.tenant import require_tenant

from ..repository.document_repository import KnowledgeDocumentRepository
from ..repository.knowledge_info_repository import KnowledgeInfoRepository

logger = logging.getLogger(__name__)

DEFAULT_MAX_BYTES = 50 * 1024 * 1024


def _max_bytes() -> int:
    try:
        return int(os.getenv("TABLE_LIGHT_QUERY_MAX_BYTES", str(DEFAULT_MAX_BYTES)))
    except ValueError:
        return DEFAULT_MAX_BYTES


def _render_value(value: Any) -> str:
    return "" if value is None else str(value)


def _render_answer(result: dict) -> str:
    """确定性文本：不调模型，只把执行结果按单位渲染成答案。"""
    columns = result.get("columns") or []
    rows = result.get("rows") or []
    if not columns or not rows:
        return "表格查询没有返回数据"
    if len(columns) == 1 and len(rows) == 1 and len(rows[0]) == 1:
        column = columns[0]
        unit = column.get("unit") or ""
        value = _render_value(rows[0][0])
        return f"{column.get('display_name') or column.get('name')} = {value}" + (
            f" {unit}" if unit else ""
        )
    header = " | ".join(
        str(column.get("display_name") or column.get("name")) for column in columns
    )
    lines = [header, "-" * len(header)]
    for row in rows:
        cells: list[str] = []
        for index, column in enumerate(columns):
            value = _render_value(row[index] if index < len(row) else "")
            unit = column.get("unit") or ""
            if unit and value and unit not in value:
                value = f"{value} {unit}"
            cells.append(value)
        lines.append(" | ".join(cells))
    return "```\n" + "\n".join(lines) + "\n```"


def _source_of(document: TableDocument, doc, row_range: dict | None = None) -> dict:
    return {
        "doc_id": getattr(doc, "id", ""),
        "file_name": getattr(doc, "file_name", ""),
        "sheet": document.sheet_name,
        "table_index": document.table_index,
        "origin": dict(document.origin or {}),
        "fidelity": document.fidelity,
        "row_range": row_range or {},
    }


async def query_table_bytes(
    data: bytes,
    file_name: str,
    table_index: int,
    question: str,
    *,
    tenant_id: str = "",
    knowledge_base_id: str = "",
    document_id: str = "",
    user_id: str = "",
    trace_id: str = "",
    doc: Any = None,
) -> dict:
    """字节 → 执行结果（不读库、不写库；供服务层与单测共用）。"""
    documents = read_table_documents_from_bytes(data, file_name)
    if not documents:
        return {
            "ok": False,
            "reason_code": TABLE_NOT_ANSWERABLE,
            "reason": "该文件不是可解析的 xlsx/csv 表格",
        }
    document = next(
        (item for item in documents if item.table_index == int(table_index)),
        None,
    )
    if document is None:
        return {
            "ok": False,
            "reason_code": TABLE_NOT_ANSWERABLE,
            "reason": f"表格索引不存在: {table_index}",
        }
    if document.fidelity != FIDELITY_VERIFIED:
        return {
            "ok": False,
            "reason_code": TABLE_NOT_ANSWERABLE,
            "reason": "该表格未通过可信度检查，不能进行临时问表",
            "fidelity": document.fidelity,
            "reasons": list(document.reasons or []),
        }

    scope = {
        "tenant_id": tenant_id,
        "knowledge_base_id": knowledge_base_id,
        "document_id": document_id,
        "user_id": user_id,
        "trace_id": trace_id,
    }
    plan_result = await generate_table_plan(question, document, scope=scope)
    if not plan_result.get("ok"):
        return {
            **plan_result,
            "source": _source_of(document, doc),
        }
    result = query_table(document, plan_result.get("plan"))
    if not result.get("ok"):
        return {
            **result,
            "plan": plan_result.get("plan"),
            "source": _source_of(document, doc),
        }
    return {
        **result,
        "answer": _render_answer(result),
        "plan": plan_result.get("plan"),
        "source": _source_of(
            document, doc, result.get("matched_row_range") or {},
        ),
    }


class TableLightQueryService:
    async def query(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_id: str,
        table_index: int,
        question: str,
        *,
        user_id: str = "",
        trace_id: str = "",
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            kb = await KnowledgeInfoRepository(session).get_by_id(
                knowledge_base_id, tenant_id,
            )
            if kb is None:
                return {
                    "ok": False,
                    "reason_code": TABLE_NOT_ANSWERABLE,
                    "reason": "知识库不存在",
                }
            if bool(getattr(kb, "structured_enabled", False)):
                return {
                    "ok": False,
                    "reason_code": "not_applicable",
                    "reason": "该知识库已启用结构化数据，应走正式数据问数链路",
                }
            doc = await KnowledgeDocumentRepository(session).get_by_id(
                document_id, tenant_id,
            )
            if doc is None or str(getattr(doc, "knowledge_base_id", "")) != str(
                knowledge_base_id
            ):
                return {
                    "ok": False,
                    "reason_code": TABLE_NOT_ANSWERABLE,
                    "reason": "文档不存在或不属于该知识库",
                }
            file_size = int(getattr(doc, "file_size", 0) or 0)
            if file_size > _max_bytes():
                return {
                    "ok": False,
                    "reason_code": TABLE_NOT_ANSWERABLE,
                    "reason": f"文件超过临时问表上限 {_max_bytes()} 字节",
                }
            storage_backend = getattr(doc, "storage_backend", "local") or "local"
            storage_key = getattr(doc, "storage_key", "") or ""

        try:
            data = await get_object_storage_for(storage_backend).get_bytes(
                storage_key
            )
        except Exception as exc:  # noqa: BLE001 — 取原文件失败不回退自由计算
            logger.warning(
                "table light query read file failed (doc=%s): %s",
                document_id, exc,
            )
            return {
                "ok": False,
                "reason_code": TABLE_NOT_ANSWERABLE,
                "reason": "读取原始文件失败",
            }

        return await query_table_bytes(
            data,
            getattr(doc, "file_name", "") or "",
            table_index,
            question,
            tenant_id=tenant_id,
            knowledge_base_id=knowledge_base_id,
            document_id=document_id,
            user_id=user_id,
            trace_id=trace_id,
            doc=doc,
        )


__all__ = ["TableLightQueryService", "query_table_bytes"]
