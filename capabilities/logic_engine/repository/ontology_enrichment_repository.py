"""OWL 语义增强配置与冻结结果仓储。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.ontology_enrichment import (
    LogicOntologyEnrichment,
    LogicOntologyEnrichmentConfig,
)


class OntologyEnrichmentConfigRepository(BaseRepository[LogicOntologyEnrichmentConfig]):
    model = LogicOntologyEnrichmentConfig

    async def get_by_scope(
        self, tenant_id: str, knowledge_base_id: str, scope: str,
    ) -> Optional[LogicOntologyEnrichmentConfig]:
        result = await self.session.execute(
            select(LogicOntologyEnrichmentConfig).where(
                LogicOntologyEnrichmentConfig.tenant_id == require_tenant(tenant_id),
                LogicOntologyEnrichmentConfig.knowledge_base_id == knowledge_base_id,
                LogicOntologyEnrichmentConfig.scope == scope,
            )
        )
        return result.scalars().first()


class OntologyEnrichmentRepository(BaseRepository[LogicOntologyEnrichment]):
    model = LogicOntologyEnrichment

    async def get_existing(
        self,
        tenant_id: str,
        *,
        snapshot_id: str,
        document_input_id: str,
        ontology_context_hash: str,
        abox_hash: str,
        mode: str,
        enrichment_version: str,
    ) -> Optional[LogicOntologyEnrichment]:
        result = await self.session.execute(
            select(LogicOntologyEnrichment).where(
                LogicOntologyEnrichment.tenant_id == require_tenant(tenant_id),
                LogicOntologyEnrichment.snapshot_id == snapshot_id,
                LogicOntologyEnrichment.document_input_id == document_input_id,
                LogicOntologyEnrichment.ontology_context_hash == ontology_context_hash,
                LogicOntologyEnrichment.abox_hash == abox_hash,
                LogicOntologyEnrichment.mode == mode,
                LogicOntologyEnrichment.enrichment_version == enrichment_version,
            )
        )
        return result.scalars().first()

    async def list_by_snapshot(
        self, tenant_id: str, snapshot_id: str,
    ) -> Sequence[LogicOntologyEnrichment]:
        result = await self.session.execute(
            select(LogicOntologyEnrichment).where(
                LogicOntologyEnrichment.tenant_id == require_tenant(tenant_id),
                LogicOntologyEnrichment.snapshot_id == snapshot_id,
            ).order_by(LogicOntologyEnrichment.document_input_id)
        )
        return result.scalars().all()

    async def list_for_document(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        document_input_id: str,
    ) -> Sequence[LogicOntologyEnrichment]:
        result = await self.session.execute(
            select(LogicOntologyEnrichment).where(
                LogicOntologyEnrichment.tenant_id == require_tenant(tenant_id),
                LogicOntologyEnrichment.knowledge_base_id == knowledge_base_id,
                LogicOntologyEnrichment.document_input_id == document_input_id,
            ).order_by(LogicOntologyEnrichment.created_at.desc())
        )
        return result.scalars().all()


__all__ = ["OntologyEnrichmentConfigRepository", "OntologyEnrichmentRepository"]
