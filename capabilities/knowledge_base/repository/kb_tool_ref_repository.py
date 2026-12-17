"""Knowledge Base — kb_tool_refs 仓储。"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository

from capabilities.knowledge_base.models.kb_tool_ref import KbToolRef


class KbToolRefRepository(BaseRepository[KbToolRef]):
    model = KbToolRef

    async def list_by_kb(self, tenant_id: str, knowledge_base_id: str) -> list[KbToolRef]:
        result = await self.session.execute(
            select(KbToolRef).where(
                KbToolRef.tenant_id == tenant_id,
                KbToolRef.knowledge_base_id == knowledge_base_id,
                KbToolRef.is_deleted == 0,
            ).order_by(KbToolRef.created_at.asc())
        )
        return list(result.scalars().all())

    async def get_active(self, tenant_id: str, knowledge_base_id: str, tool_id: str) -> Optional[KbToolRef]:
        result = await self.session.execute(
            select(KbToolRef).where(
                KbToolRef.tenant_id == tenant_id,
                KbToolRef.knowledge_base_id == knowledge_base_id,
                KbToolRef.tool_id == tool_id,
                KbToolRef.is_deleted == 0,
            )
        )
        return result.scalars().first()

    async def get_active_by_id(self, tenant_id: str, knowledge_base_id: str, ref_id: str) -> Optional[KbToolRef]:
        result = await self.session.execute(
            select(KbToolRef).where(
                KbToolRef.id == ref_id,
                KbToolRef.tenant_id == tenant_id,
                KbToolRef.knowledge_base_id == knowledge_base_id,
                KbToolRef.is_deleted == 0,
            )
        )
        return result.scalars().first()

    async def get_required(self, tenant_id: str, knowledge_base_id: str, ref_id: str) -> KbToolRef:
        result = await self.session.execute(
            select(KbToolRef).where(
                KbToolRef.id == ref_id,
                KbToolRef.tenant_id == tenant_id,
                KbToolRef.knowledge_base_id == knowledge_base_id,
                KbToolRef.is_deleted == 0,
            )
        )
        obj = result.scalars().first()
        if obj is None:
            from jonex_core.common.exceptions import ResourceNotFoundError
            raise ResourceNotFoundError(message="kb_tool_ref 不存在")
        return obj


__all__ = ["KbToolRefRepository"]
