"""规则引擎知识库与文件的仓储。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import func, select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.logic_kb import LogicKbTool, LogicKnowledgeDocument, LogicKnowledgeInfo


class LogicKnowledgeInfoRepository(BaseRepository[LogicKnowledgeInfo]):
    """只读：写入口在平台侧（`knowledge_base.knowledge_info` 的触发器）。"""

    model = LogicKnowledgeInfo

    async def get_scoped(self, tenant_id: str, knowledge_base_id: str) -> Optional[LogicKnowledgeInfo]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKnowledgeInfo).where(
                LogicKnowledgeInfo.id == knowledge_base_id,
                LogicKnowledgeInfo.tenant_id == tenant_id,
                LogicKnowledgeInfo.is_deleted == 0,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_space(
        self, tenant_id: str, *, space_id: str = "",
    ) -> Sequence[LogicKnowledgeInfo]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(LogicKnowledgeInfo).where(
            LogicKnowledgeInfo.tenant_id == tenant_id,
            LogicKnowledgeInfo.is_deleted == 0,
        )
        if space_id:
            stmt = stmt.where(LogicKnowledgeInfo.space_id == space_id)
        result = await self.session.execute(
            stmt.order_by(LogicKnowledgeInfo.created_at.desc())
        )
        return result.scalars().all()


class LogicKnowledgeDocumentRepository(BaseRepository[LogicKnowledgeDocument]):
    model = LogicKnowledgeDocument

    async def get_scoped(
        self, tenant_id: str, document_id: str,
    ) -> Optional[LogicKnowledgeDocument]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKnowledgeDocument).where(
                LogicKnowledgeDocument.id == document_id,
                LogicKnowledgeDocument.tenant_id == tenant_id,
                LogicKnowledgeDocument.is_deleted == 0,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str, *, folder_id: str = "",
    ) -> Sequence[LogicKnowledgeDocument]:
        tenant_id = require_tenant(tenant_id)
        stmt = select(LogicKnowledgeDocument).where(
            LogicKnowledgeDocument.tenant_id == tenant_id,
            LogicKnowledgeDocument.knowledge_base_id == knowledge_base_id,
            LogicKnowledgeDocument.is_deleted == 0,
        )
        if folder_id:
            stmt = stmt.where(LogicKnowledgeDocument.folder_id == folder_id)
        result = await self.session.execute(
            stmt.order_by(LogicKnowledgeDocument.created_at.asc())
        )
        return result.scalars().all()

    async def find_by_content_hash(
        self, tenant_id: str, knowledge_base_id: str, content_hash: str,
    ) -> Optional[LogicKnowledgeDocument]:
        """同内容复用（规制文件按内容去重：同一份文件重复导入不再解析第二遍）。"""
        if not content_hash:
            return None
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKnowledgeDocument).where(
                LogicKnowledgeDocument.tenant_id == tenant_id,
                LogicKnowledgeDocument.knowledge_base_id == knowledge_base_id,
                LogicKnowledgeDocument.content_hash == content_hash,
                LogicKnowledgeDocument.is_deleted == 0,
            ).order_by(LogicKnowledgeDocument.created_at.asc())
        )
        return result.scalars().first()

    async def count_by_kb(self, tenant_id: str, knowledge_base_id: str) -> int:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(func.count()).select_from(LogicKnowledgeDocument).where(
                LogicKnowledgeDocument.tenant_id == tenant_id,
                LogicKnowledgeDocument.knowledge_base_id == knowledge_base_id,
                LogicKnowledgeDocument.is_deleted == 0,
            )
        )
        return int(result.scalar_one() or 0)

    async def list_by_folder(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Sequence[LogicKnowledgeDocument]:
        """按目录聚合（批次目录栏要按 folder_id 数材料）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKnowledgeDocument).where(
                LogicKnowledgeDocument.tenant_id == tenant_id,
                LogicKnowledgeDocument.knowledge_base_id == knowledge_base_id,
                LogicKnowledgeDocument.is_deleted == 0,
            ).order_by(LogicKnowledgeDocument.folder_id, LogicKnowledgeDocument.created_at)
        )
        return result.scalars().all()


__all__ = ["LogicKnowledgeDocumentRepository", "LogicKnowledgeInfoRepository"]


class LogicKbToolRepository(BaseRepository[LogicKbTool]):
    """只读：写入口在平台侧（knowledge_base.kb_tools 的触发器）。"""

    model = LogicKbTool

    async def get_scoped(self, tenant_id: str, tool_id: str) -> Optional[LogicKbTool]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKbTool).where(
                LogicKbTool.id == tool_id,
                LogicKbTool.tenant_id == tenant_id,
                LogicKbTool.is_deleted == 0,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Sequence[LogicKbTool]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicKbTool).where(
                LogicKbTool.tenant_id == tenant_id,
                LogicKbTool.knowledge_base_id == knowledge_base_id,
                LogicKbTool.is_deleted == 0,
            ).order_by(LogicKbTool.created_at.asc())
        )
        return result.scalars().all()
