"""审查配置仓储：领域包、KB 实例行、规制与覆盖。"""

from __future__ import annotations

from typing import Optional, Sequence

from sqlalchemy import func, select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from ..models.logic_config import (
    LogicReviewProfile,
    LogicDomain,
    LogicDomainPackage,
    LogicRegulation,
    LogicRegulationOverride,
)


class DomainPackageRepository(BaseRepository[LogicDomainPackage]):
    """平台内置领域包（无 tenant_id，属于平台共享配置）。"""

    model = LogicDomainPackage

    async def get_by_scope_version(self, scope: str, package_version: int) -> Optional[LogicDomainPackage]:
        result = await self.session.execute(
            select(LogicDomainPackage).where(
                LogicDomainPackage.scope == scope,
                LogicDomainPackage.package_version == package_version,
            )
        )
        return result.scalar_one_or_none()

    async def latest_for_scope(self, scope: str) -> Optional[LogicDomainPackage]:
        result = await self.session.execute(
            select(LogicDomainPackage)
            .where(LogicDomainPackage.scope == scope, LogicDomainPackage.enabled.is_(True))
            .order_by(LogicDomainPackage.package_version.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def max_version_for_scope(self, scope: str) -> int:
        result = await self.session.execute(
            select(func.max(LogicDomainPackage.package_version)).where(
                LogicDomainPackage.scope == scope,
            )
        )
        return int(result.scalar() or 0)

    async def list_versions(self, scope: str) -> Sequence[LogicDomainPackage]:
        result = await self.session.execute(
            select(LogicDomainPackage)
            .where(LogicDomainPackage.scope == scope)
            .order_by(LogicDomainPackage.package_version.desc())
        )
        return result.scalars().all()

    async def list_enabled(self) -> Sequence[LogicDomainPackage]:
        """只有启用中的包（知识库绑定领域时用：停用的版本不该出现在候选里）。"""
        result = await self.session.execute(
            select(LogicDomainPackage)
            .where(LogicDomainPackage.enabled.is_(True))
            .order_by(LogicDomainPackage.scope, LogicDomainPackage.package_version.desc())
        )
        return result.scalars().all()

    async def list_all(self) -> Sequence[LogicDomainPackage]:
        """全部包，含已停用/被新版取代的版本（平台管理页要看到完整清单）。"""
        result = await self.session.execute(
            select(LogicDomainPackage)
            .order_by(LogicDomainPackage.scope, LogicDomainPackage.package_version.desc())
        )
        return result.scalars().all()


class ReviewProfileRepository(BaseRepository[LogicReviewProfile]):
    """审查方案（租户级：每个租户维护自己的判定口径与基线规则包）。"""

    model = LogicReviewProfile

    async def get_by_scope_version(
        self, tenant_id: str, scope: str, profile_version: int,
    ) -> Optional[LogicReviewProfile]:
        result = await self.session.execute(
            select(LogicReviewProfile).where(
                LogicReviewProfile.tenant_id == tenant_id,
                LogicReviewProfile.scope == scope,
                LogicReviewProfile.profile_version == profile_version,
            )
        )
        return result.scalar_one_or_none()

    async def latest_for_scope(self, tenant_id: str, scope: str) -> Optional[LogicReviewProfile]:
        result = await self.session.execute(
            select(LogicReviewProfile)
            .where(
                LogicReviewProfile.tenant_id == tenant_id,
                LogicReviewProfile.scope == scope,
                LogicReviewProfile.enabled.is_(True),
            )
            .order_by(LogicReviewProfile.profile_version.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def max_version_for_scope(self, tenant_id: str, scope: str) -> int:
        result = await self.session.execute(
            select(func.max(LogicReviewProfile.profile_version)).where(
                LogicReviewProfile.tenant_id == tenant_id,
                LogicReviewProfile.scope == scope,
            )
        )
        return int(result.scalar() or 0)

    async def list_versions(self, tenant_id: str, scope: str) -> Sequence[LogicReviewProfile]:
        result = await self.session.execute(
            select(LogicReviewProfile)
            .where(
                LogicReviewProfile.tenant_id == tenant_id,
                LogicReviewProfile.scope == scope,
            )
            .order_by(LogicReviewProfile.profile_version.desc())
        )
        return result.scalars().all()

    async def list_for_tenant(
        self, tenant_id: str, *, include_disabled: bool = False,
    ) -> Sequence[LogicReviewProfile]:
        stmt = select(LogicReviewProfile).where(LogicReviewProfile.tenant_id == tenant_id)
        if not include_disabled:
            stmt = stmt.where(LogicReviewProfile.enabled.is_(True))
        result = await self.session.execute(
            stmt.order_by(LogicReviewProfile.scope, LogicReviewProfile.profile_version.desc())
        )
        return result.scalars().all()

    async def list_enabled(self, tenant_id: str) -> Sequence[LogicReviewProfile]:
        result = await self.session.execute(
            select(LogicReviewProfile)
            .where(
                LogicReviewProfile.tenant_id == tenant_id,
                LogicReviewProfile.enabled.is_(True),
            )
            .order_by(LogicReviewProfile.scope, LogicReviewProfile.profile_version.desc())
        )
        return result.scalars().all()

class DomainRepository(BaseRepository[LogicDomain]):
    """KB 绑定的领域包实例行。"""

    model = LogicDomain

    async def get_by_scope(
        self, tenant_id: str, knowledge_base_id: str, scope: str,
    ) -> Optional[LogicDomain]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicDomain).where(
                LogicDomain.tenant_id == tenant_id,
                LogicDomain.knowledge_base_id == knowledge_base_id,
                LogicDomain.scope == scope,
            )
        )
        return result.scalar_one_or_none()

    async def list_by_kb(self, tenant_id: str, knowledge_base_id: str) -> Sequence[LogicDomain]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicDomain)
            .where(
                LogicDomain.tenant_id == tenant_id,
                LogicDomain.knowledge_base_id == knowledge_base_id,
            )
            .order_by(LogicDomain.scope)
        )
        return result.scalars().all()


class RegulationRepository(BaseRepository[LogicRegulation]):
    """规制（tenant_id 可空：空值代表平台基线包）。"""

    model = LogicRegulation

    async def get_scoped(self, tenant_id: str, regulation_id: str) -> Optional[LogicRegulation]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulation).where(
                LogicRegulation.id == regulation_id,
                LogicRegulation.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def latest_published(self, tenant_id: str, knowledge_base_id: str) -> Optional[LogicRegulation]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulation)
            .where(
                LogicRegulation.tenant_id == tenant_id,
                LogicRegulation.knowledge_base_id == knowledge_base_id,
                LogicRegulation.published.is_(True),
            )
            .order_by(LogicRegulation.updated_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def list_published(
        self, tenant_id: str, knowledge_base_id: str,
    ) -> Sequence[LogicRegulation]:
        """该知识库全部已发布规制（多份规则文件并存，冲突交人工裁决）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulation).where(
                LogicRegulation.tenant_id == tenant_id,
                LogicRegulation.knowledge_base_id == knowledge_base_id,
                LogicRegulation.published.is_(True),
            )
            .order_by(LogicRegulation.updated_at.desc())
        )
        return result.scalars().all()

    async def list_by_kb(self, tenant_id: str, knowledge_base_id: str) -> Sequence[LogicRegulation]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulation)
            .where(
                LogicRegulation.tenant_id == tenant_id,
                LogicRegulation.knowledge_base_id == knowledge_base_id,
            )
            .order_by(LogicRegulation.created_at.desc())
        )
        return result.scalars().all()


class RegulationOverrideRepository(BaseRepository[LogicRegulationOverride]):
    """KB 对规制的覆盖记录。"""

    model = LogicRegulationOverride

    async def list_by_regulation(
        self, tenant_id: str, knowledge_base_id: str, regulation_id: str,
    ) -> Sequence[LogicRegulationOverride]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulationOverride)
            .where(
                LogicRegulationOverride.tenant_id == tenant_id,
                LogicRegulationOverride.knowledge_base_id == knowledge_base_id,
                LogicRegulationOverride.regulation_id == regulation_id,
            )
            .order_by(LogicRegulationOverride.created_at)
        )
        return result.scalars().all()

    async def get_by_rule(
        self, tenant_id: str, regulation_id: str, rule_id: str,
    ) -> Optional[LogicRegulationOverride]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(LogicRegulationOverride).where(
                LogicRegulationOverride.tenant_id == tenant_id,
                LogicRegulationOverride.regulation_id == regulation_id,
                LogicRegulationOverride.rule_id == rule_id,
            )
        )
        return result.scalar_one_or_none()
