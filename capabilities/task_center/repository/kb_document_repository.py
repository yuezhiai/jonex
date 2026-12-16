#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""知识库文档占用探针（跨 schema 只读，2026-11-18 加）。

任务定义执行时，`inputs.document` 里的文档必须：
1. 存在、属于当前租户、属于 `inputs.knowledge_id` 指向的知识库、未删除；
2. **尚未被任何在途任务接管**（`task_center_documents` 的 `submitting` / `managed`）。

⚠️ 与 `SpaceRepository` 同一模式：**不 import 知识库服务**，只读两张表。
这里只是**提前拒绝**，最终裁决仍在运行方的懒建接管行那一步（并发窗口由它兜）。
"""

from typing import Any, Dict, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_STMT = text(
    "SELECT d.is_deleted, "
    "       ki.space_id AS kb_space_id, "
    "       (SELECT tc.task_id "
    "          FROM knowledge_base.task_center_documents tc "
    "         WHERE tc.document_id = d.id "
    "           AND tc.state IN ('submitting', 'managed') "
    "         LIMIT 1) AS active_task_id "
    "  FROM knowledge_base.knowledge_documents d "
    "  LEFT JOIN knowledge_base.knowledge_info ki "
    "         ON ki.id = d.knowledge_base_id "
    "        AND ki.tenant_id = d.tenant_id "
    "        AND ki.is_deleted = 0 "
    " WHERE d.id = :document_id "
    "   AND d.tenant_id = :tenant_id "
    "   AND d.knowledge_base_id = :knowledge_base_id "
    " LIMIT 1"
)


async def document_usage(
    session: AsyncSession,
    tenant_id: str,
    knowledge_base_id: str,
    document_id: str,
) -> Optional[Dict[str, Any]]:
    """返回 `{is_deleted, active_task_id}`；文档不存在/不属于该租户或该库时返回 `None`。"""
    row = (
        await session.execute(
            _STMT,
            {
                "tenant_id": tenant_id,
                "knowledge_base_id": knowledge_base_id,
                "document_id": document_id,
            },
        )
    ).first()
    if row is None:
        return None
    return {
        "is_deleted": bool(row[0]),
        "kb_space_id": row[1],
        "active_task_id": row[2],
    }


_KB_SCOPE_STMT = text(
    "SELECT ki.space_id, ki.is_deleted, ki.kb_type "
    "  FROM knowledge_base.knowledge_info ki "
    " WHERE ki.id = :id AND ki.tenant_id = :tenant_id "
    " LIMIT 1"
)

_DOC_SCOPE_STMT = text(
    "SELECT d.knowledge_base_id, d.is_deleted, "
    "       ki.space_id AS kb_space_id "
    "  FROM knowledge_base.knowledge_documents d "
    "  LEFT JOIN knowledge_base.knowledge_info ki "
    "         ON ki.id = d.knowledge_base_id "
    "        AND ki.tenant_id = d.tenant_id "
    "        AND ki.is_deleted = 0 "
    " WHERE d.id = :document_id AND d.tenant_id = :tenant_id "
    " LIMIT 1"
)

_BATCH_SCOPE_STMT = text(
    "SELECT b.knowledge_base_id, b.space_id, b.is_deleted, "
    "       ki.space_id AS kb_space_id "
    "  FROM knowledge_base.kb_managed_ingestion_batches b "
    "  LEFT JOIN knowledge_base.knowledge_info ki "
    "         ON ki.id = b.knowledge_base_id "
    "        AND ki.tenant_id = b.tenant_id "
    "        AND ki.is_deleted = 0 "
    " WHERE b.id = :batch_id AND b.tenant_id = :tenant_id "
    " LIMIT 1"
)


async def knowledge_base_scope(
    session: AsyncSession, tenant_id: str, knowledge_base_id: str
) -> Optional[Dict[str, Any]]:
    """返回知识库的 `{space_id, is_deleted, kb_type}`；不存在返回 None。"""
    row = (
        await session.execute(
            _KB_SCOPE_STMT,
            {"id": knowledge_base_id, "tenant_id": tenant_id},
        )
    ).first()
    if row is None:
        return None
    return {
        "space_id": row[0],
        "is_deleted": bool(row[1]),
        "kb_type": str(row[2] or "") if len(row) > 2 else "",
    }


async def document_scope(
    session: AsyncSession, tenant_id: str, document_id: str
) -> Optional[Dict[str, Any]]:
    """返回文档的 `{knowledge_base_id, is_deleted, kb_space_id}`；不存在返回 None。"""
    row = (
        await session.execute(
            _DOC_SCOPE_STMT,
            {"document_id": document_id, "tenant_id": tenant_id},
        )
    ).first()
    if row is None:
        return None
    return {
        "knowledge_base_id": row[0],
        "is_deleted": bool(row[1]),
        "kb_space_id": row[2],
    }


async def managed_batch_scope(
    session: AsyncSession, tenant_id: str, batch_id: str
) -> Optional[Dict[str, Any]]:
    """返回受管入湖批次的 `{knowledge_base_id, space_id, is_deleted, kb_space_id}`。"""
    row = (
        await session.execute(
            _BATCH_SCOPE_STMT,
            {"batch_id": batch_id, "tenant_id": tenant_id},
        )
    ).first()
    if row is None:
        return None
    return {
        "knowledge_base_id": row[0],
        "space_id": row[1],
        "is_deleted": bool(row[2]),
        "kb_space_id": row[3],
    }


__all__ = [
    "document_scope",
    "document_usage",
    "knowledge_base_scope",
    "managed_batch_scope",
]
