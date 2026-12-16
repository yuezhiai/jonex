"""
业务领域 — AI Skill MCP 化 Repository

- SkillCatalogRepository: 平台共享 Skill 目录，不传租户
- TenantSkillRepository: 租户技能启用状态，必须传租户
"""
from sqlalchemy import and_, func, or_, select

from jonex_core.common.repository import BaseRepository
from jonex_core.common.tenant import require_tenant

from capabilities.business_domain.models.skill import SkillCatalog, TenantSkill


class SkillCatalogRepository(BaseRepository[SkillCatalog]):
    model = SkillCatalog

    async def list_published(
        self,
        offset: int,
        limit: int,
        category: str | None = None,
        keyword: str | None = None,
        scope: str | None = None,
        owner_id: str | None = None,
        visible_to_tenant: str | None = None,
        kind: str | None = None,
    ) -> list[SkillCatalog]:
        filters = [
            SkillCatalog.is_deleted == 0,
            SkillCatalog.status == "published",
        ]
        # 统一工具注册表：scope/owner 过滤是可选的，不传保持旧行为（阶段 A）
        if scope is not None:
            filters.append(SkillCatalog.scope == scope)
        if owner_id is not None:
            filters.append(SkillCatalog.owner_id == owner_id)
        if visible_to_tenant is not None:
            # 租户可见性（统一工具注册表）：platform 全体可见 + tenant 仅 owner 可见
            filters.append(or_(
                SkillCatalog.scope == "platform",
                and_(SkillCatalog.scope == "tenant", SkillCatalog.owner_id == visible_to_tenant),
            ))
        if kind:
            filters.append(SkillCatalog.kind == kind)
        if category:
            filters.append(SkillCatalog.category == category)
        if keyword:
            pattern = f"%{keyword}%"
            filters.append(or_(
                SkillCatalog.name.ilike(pattern),
                SkillCatalog.description.ilike(pattern),
            ))

        result = await self.session.execute(
            select(SkillCatalog)
            .where(and_(*filters))
            .order_by(SkillCatalog.created_at.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(result.scalars().all())

    async def count_published(
        self,
        category: str | None = None,
        keyword: str | None = None,
        visible_to_tenant: str | None = None,
        kind: str | None = None,
    ) -> int:
        filters = [
            SkillCatalog.is_deleted == 0,
            SkillCatalog.status == "published",
        ]
        if kind:
            filters.append(SkillCatalog.kind == kind)
        if category:
            filters.append(SkillCatalog.category == category)
        if keyword:
            pattern = f"%{keyword}%"
            filters.append(or_(
                SkillCatalog.name.ilike(pattern),
                SkillCatalog.description.ilike(pattern),
            ))
        if visible_to_tenant is not None:
            filters.append(or_(
                SkillCatalog.scope == "platform",
                and_(SkillCatalog.scope == "tenant", SkillCatalog.owner_id == visible_to_tenant),
            ))

        result = await self.session.execute(
            select(func.count()).select_from(SkillCatalog).where(and_(*filters))
        )
        return int(result.scalar_one())

    async def get_published_required(self, skill_id: str) -> SkillCatalog:
        """获取已发布 Skill，不存在则抛异常"""
        return await self.get_required_shared(skill_id)

    async def get_by_scope_owner_name(
        self, scope: str, owner_id: str, tool_name: str,
    ) -> SkillCatalog | None:
        """按统一工具身份查一条未删除的目录行（阶段 A 用于写入侧查重）。"""
        result = await self.session.execute(
            select(SkillCatalog).where(
                SkillCatalog.scope == scope,
                SkillCatalog.owner_id == owner_id,
                SkillCatalog.tool_name == tool_name,
                SkillCatalog.is_deleted == 0,
            )
        )
        return result.scalars().first()


class TenantSkillRepository(BaseRepository[TenantSkill]):
    model = TenantSkill

    async def list_by_skill_ids(
        self, tenant_id: str, skill_ids: list[str],
    ) -> list[TenantSkill]:
        tenant_id = require_tenant(tenant_id)
        if not skill_ids:
            return []
        result = await self.session.execute(
            select(TenantSkill).where(
                TenantSkill.tenant_id == tenant_id,
                TenantSkill.skill_id.in_(skill_ids),
                TenantSkill.is_deleted == 0,
            )
        )
        return list(result.scalars().all())

    async def get_by_skill_id(
        self, tenant_id: str, skill_id: str,
    ) -> TenantSkill | None:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(TenantSkill).where(
                TenantSkill.tenant_id == tenant_id,
                TenantSkill.skill_id == skill_id,
                TenantSkill.is_deleted == 0,
            )
        )
        return result.scalar_one_or_none()
