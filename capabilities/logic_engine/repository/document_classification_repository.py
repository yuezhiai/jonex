"""文档分类仓储：分类字典 + 文档当前分类。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.document_classification import LogicDocumentCategory, LogicDocumentClassification


class DocumentCategoryRepository(BaseRepository[LogicDocumentCategory]):
    model = LogicDocumentCategory

    async def list_by_scope(
        self, tenant_id: str, knowledge_base_id: str, scope: str, *, enabled_only: bool = False,
    ) -> Sequence[LogicDocumentCategory]:
        stmt = select(LogicDocumentCategory).where(
            LogicDocumentCategory.tenant_id == require_tenant(tenant_id),
            LogicDocumentCategory.knowledge_base_id == knowledge_base_id,
            LogicDocumentCategory.scope == scope,
        )
        if enabled_only:
            stmt = stmt.where(LogicDocumentCategory.enabled.is_(True))
        result = await self.session.execute(stmt.order_by(LogicDocumentCategory.code))
        return result.scalars().all()

    async def get_by_code(
        self, tenant_id: str, knowledge_base_id: str, scope: str, code: str,
    ) -> Optional[LogicDocumentCategory]:
        result = await self.session.execute(
            select(LogicDocumentCategory).where(
                LogicDocumentCategory.tenant_id == require_tenant(tenant_id),
                LogicDocumentCategory.knowledge_base_id == knowledge_base_id,
                LogicDocumentCategory.scope == scope,
                LogicDocumentCategory.code == code,
            )
        )
        return result.scalars().first()


class DocumentClassificationRepository(BaseRepository[LogicDocumentClassification]):
    model = LogicDocumentClassification

    async def get_one(
        self, tenant_id: str, knowledge_base_id: str, scope: str,
        document_id: str, document_version_no: int,
    ) -> Optional[LogicDocumentClassification]:
        result = await self.session.execute(
            select(LogicDocumentClassification).where(
                LogicDocumentClassification.tenant_id == require_tenant(tenant_id),
                LogicDocumentClassification.knowledge_base_id == knowledge_base_id,
                LogicDocumentClassification.scope == scope,
                LogicDocumentClassification.document_id == document_id,
                LogicDocumentClassification.document_version_no == document_version_no,
            )
        )
        return result.scalars().first()

    async def list_by_document(
        self, tenant_id: str, knowledge_base_id: str, document_id: str,
    ) -> Sequence[LogicDocumentClassification]:
        result = await self.session.execute(
            select(LogicDocumentClassification).where(
                LogicDocumentClassification.tenant_id == require_tenant(tenant_id),
                LogicDocumentClassification.knowledge_base_id == knowledge_base_id,
                LogicDocumentClassification.document_id == document_id,
            ).order_by(LogicDocumentClassification.document_version_no)
        )
        return result.scalars().all()
