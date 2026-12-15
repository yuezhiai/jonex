# -*- coding: utf-8 -*-
"""阶段一：结构化数据资产运行 / 转换版本 / semantic 发布记录仓储。"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository

from ..models.structured_data_asset import (
    KbDataIngestionRun,
    KbDataTransformationVersion,
    KbManagedIngestionBatch,
    KbSemanticPublication,
)


class KbDataIngestionRunRepository(BaseRepository[KbDataIngestionRun]):
    model = KbDataIngestionRun

    async def get_by_key(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        asset_id: str,
        source_hash: str,
        table_sig: str,
        table_index: int,
    ) -> Optional[KbDataIngestionRun]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.asset_id == asset_id,
                self.model.source_hash == source_hash,
                self.model.table_sig == table_sig,
                self.model.table_index == table_index,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def has_pending_review(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> bool:
        """该资产是否已进入人工确认队列；自动发布不得越过它。"""
        stmt = (
            select(self.model.id)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.asset_id == asset_id,
                self.model.status == "pending_review",
                self.model.is_deleted == 0,
            )
            .limit(1)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str, *, limit: int = 100,
    ) -> list[KbDataIngestionRun]:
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


class KbDataTransformationVersionRepository(
    BaseRepository[KbDataTransformationVersion],
):
    model = KbDataTransformationVersion

    async def next_version(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> int:
        stmt = (
            select(self.model.version)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.asset_id == asset_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.version.desc())
            .limit(1)
        )
        current = (await self.session.execute(stmt)).scalar()
        return int(current or 0) + 1

    async def list_by_asset(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> list[KbDataTransformationVersion]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.asset_id == asset_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.version.desc())
        )
        return list((await self.session.execute(stmt)).scalars().all())


class KbManagedIngestionBatchRepository(
    BaseRepository[KbManagedIngestionBatch],
):
    model = KbManagedIngestionBatch

    async def get_by_snapshot(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data_source_id: str,
        asset_id: str,
        source_snapshot_hash: str,
    ) -> Optional[KbManagedIngestionBatch]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.asset_id == asset_id,
                self.model.source_snapshot_hash == source_snapshot_hash,
                self.model.status.in_(("succeeded", "reused")),
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str, *, limit: int = 200,
    ) -> list[KbManagedIngestionBatch]:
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

    async def list_by_data_source(
        self, tenant_id: str, knowledge_base_id: str, data_source_id: str,
        *, limit: int = 100,
    ) -> list[KbManagedIngestionBatch]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.data_source_id == data_source_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
            .limit(limit)
        )
        return list((await self.session.execute(stmt)).scalars().all())


class KbSemanticPublicationRepository(BaseRepository[KbSemanticPublication]):
    model = KbSemanticPublication

    async def get_active(
        self, tenant_id: str, knowledge_base_id: str, asset_id: str,
    ) -> Optional[KbSemanticPublication]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.asset_id == asset_id,
                self.model.is_deleted == 0,
                self.model.status == "active",
            )
            .order_by(self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()

    async def list_by_kb(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> list[KbSemanticPublication]:
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def get_active_by_table(
        self, tenant_id: str, knowledge_base_id: str,
        semantic_schema: str, table_name: str,
    ) -> Optional[KbSemanticPublication]:
        """按平台 semantic 物理表定位 active 发布（查询结果带批次元数据用）。"""
        stmt = (
            select(self.model)
            .where(
                self.model.tenant_id == tenant_id,
                self.model.knowledge_base_id == knowledge_base_id,
                self.model.semantic_schema == semantic_schema,
                self.model.table_name == table_name,
                self.model.status == "active",
                self.model.is_deleted == 0,
            )
            .order_by(self.model.created_at.desc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalars().first()


__all__ = [
    "KbDataIngestionRunRepository",
    "KbDataTransformationVersionRepository",
    "KbManagedIngestionBatchRepository",
    "KbSemanticPublicationRepository",
]
