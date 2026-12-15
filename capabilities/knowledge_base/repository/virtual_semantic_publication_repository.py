#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""虚拟语义发布仓储。"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import func, select, update

from jonex_core.common.repository import BaseRepository

from ..models.virtual_semantic_publication import KbVirtualSemanticPublication


class VirtualSemanticPublicationRepository(
    BaseRepository[KbVirtualSemanticPublication],
):
    model = KbVirtualSemanticPublication

    async def get_active(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> Optional[KbVirtualSemanticPublication]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.is_deleted == 0,
                self.model.status == "active",
            )
            .order_by(self.model.version.desc(), self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def get_latest(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> Optional[KbVirtualSemanticPublication]:
        """最近一版发布（active 或 archived 都算），供「只审 diff」对比。"""
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.version.desc(), self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def list_by_data_source(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> list[KbVirtualSemanticPublication]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.version.desc(), self.model.created_at.desc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str, *, limit: int = 200,
    ) -> list[KbVirtualSemanticPublication]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def next_version(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
    ) -> int:
        stmt = (
            select(func.max(self.model.version))
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.is_deleted == 0,
            )
        )
        return int((await self.session.execute(stmt)).scalar() or 0) + 1

    async def archive_active(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        *, except_id: str = "",
    ) -> int:
        conditions = [
            self.model.tenant_id == tenant_id,
            self.model.knowledge_base_id == knowledge_base_id,
            self.model.data_source_id == data_source_id,
            self.model.is_deleted == 0,
            self.model.status == "active",
        ]
        if except_id:
            conditions.append(self.model.id != except_id)
        result = await self.session.execute(
            update(self.model).where(*conditions).values(status="archived")
        )
        await self.session.flush()
        return int(result.rowcount or 0)


__all__ = ["VirtualSemanticPublicationRepository"]
