"""租户超管 API Key 仓储。

约定与 ``open_api_key_repository.py`` 同构：写操作后 ``flush()``，事务边界由
service 层持有；所有 SQL 走参数绑定，不拼接用户输入。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.business_domain.models.open_api_tenant_super_key import (
    DISABLED_REASON_NO_TENANT_ADMIN,
    OpenApiTenantSuperKey,
    OpenApiTenantSuperKeySecret,
)
from jonex_core.common.tenant import require_tenant
from jonex_core.common.tenant_admin import TENANT_ADMIN_CODE


class OpenApiTenantSuperKeyRepository:
    """聚合根仓储（按 tenant_id 收敛；自省按 key_id 单点查）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_current(self, tenant_id: str) -> Optional[OpenApiTenantSuperKey]:
        """返回租户当前未撤销的超管 Key（逻辑唯一，最多一行）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiTenantSuperKey).where(
                OpenApiTenantSuperKey.tenant_id == tenant_id,
                OpenApiTenantSuperKey.is_deleted == 0,
                OpenApiTenantSuperKey.revoked_at.is_(None),
            ).limit(1)
        )
        return result.scalar_one_or_none()

    async def get_latest(
        self, tenant_id: str
    ) -> Optional[OpenApiTenantSuperKey]:
        """返回租户最近一张超管 Key（含已撤销，用于幂等撤销/冲突判定）。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiTenantSuperKey)
            .where(
                OpenApiTenantSuperKey.tenant_id == tenant_id,
                OpenApiTenantSuperKey.is_deleted == 0,
            )
            .order_by(OpenApiTenantSuperKey.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_by_id(
        self, tenant_id: str, key_id: str
    ) -> Optional[OpenApiTenantSuperKey]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiTenantSuperKey).where(
                OpenApiTenantSuperKey.id == key_id,
                OpenApiTenantSuperKey.tenant_id == tenant_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_id_locked(
        self, tenant_id: str, key_id: str
    ) -> Optional[OpenApiTenantSuperKey]:
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(OpenApiTenantSuperKey)
            .where(
                OpenApiTenantSuperKey.id == key_id,
                OpenApiTenantSuperKey.tenant_id == tenant_id,
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_by_id_any(self, key_id: str) -> Optional[OpenApiTenantSuperKey]:
        """自省链路：secret.key_id 已知，不过滤 tenant（租户从 Key 反推）。"""
        result = await self.session.execute(
            select(OpenApiTenantSuperKey).where(OpenApiTenantSuperKey.id == key_id)
        )
        return result.scalar_one_or_none()

    async def create(self, row: OpenApiTenantSuperKey) -> OpenApiTenantSuperKey:
        self.session.add(row)
        await self.session.flush()
        return row

    async def update_fields(self, row: OpenApiTenantSuperKey, **fields):
        for field, value in fields.items():
            setattr(row, field, value)
        await self.session.flush()
        return row

    async def mark_auto_disabled(self, row: OpenApiTenantSuperKey):
        """租户无可用 tenant:admin 时持久化自动停用（自省链路调用）。"""
        now = datetime.now(timezone.utc)
        row.disabled_at = now
        row.disabled_reason = DISABLED_REASON_NO_TENANT_ADMIN
        await self.session.flush()
        return row

    async def has_usable_tenant_admin(self, tenant_id: str) -> bool:
        """目标租户是否存在可用（未删除且启用）的 tenant:admin 用户。"""
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            text(
                "SELECT 1 FROM platform.users u "
                "JOIN platform.user_roles ur "
                "  ON ur.user_id = u.id AND ur.tenant_id = u.tenant_id "
                "JOIN platform.roles r "
                "  ON r.id = ur.role_id AND r.tenant_id = u.tenant_id "
                " AND r.is_deleted = 0 "
                "JOIN platform.role_permissions rp "
                "  ON rp.tenant_id = ur.tenant_id AND rp.role_id = ur.role_id "
                "JOIN platform.permissions p ON p.id = rp.permission_id "
                "WHERE u.tenant_id = :tid AND u.is_deleted = 0 "
                "  AND u.status = 1 AND p.code = :admin_code LIMIT 1"
            ),
            {"tid": tenant_id, "admin_code": TENANT_ADMIN_CODE},
        )
        return result.first() is not None

    async def touch_last_used(self, key_id: str, ip: Optional[str]) -> None:
        """刷新最近使用痕迹；按 key_id 单点更新（自省链路，不带 tenant）。"""
        now = datetime.now(timezone.utc)
        values = {"last_used_at": now}
        if ip:
            values["last_used_ip"] = ip[:64]
        await self.session.execute(
            update(OpenApiTenantSuperKey)
            .where(OpenApiTenantSuperKey.id == key_id)
            .values(**values)
        )
        await self.session.flush()


class OpenApiTenantSuperKeySecretRepository:
    """secret 版本仓储（按 key_hash 单点命中 / 按 key_id 管理版本）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_key_hash(
        self, key_hash: str
    ) -> Optional[OpenApiTenantSuperKeySecret]:
        result = await self.session.execute(
            select(OpenApiTenantSuperKeySecret).where(
                OpenApiTenantSuperKeySecret.key_hash == key_hash
            )
        )
        return result.scalar_one_or_none()

    async def list_by_key(self, key_id: str) -> list[OpenApiTenantSuperKeySecret]:
        result = await self.session.execute(
            select(OpenApiTenantSuperKeySecret)
            .where(OpenApiTenantSuperKeySecret.key_id == key_id)
            .order_by(OpenApiTenantSuperKeySecret.version.asc())
        )
        return list(result.scalars().all())

    async def get_active(self, key_id: str) -> Optional[OpenApiTenantSuperKeySecret]:
        result = await self.session.execute(
            select(OpenApiTenantSuperKeySecret).where(
                OpenApiTenantSuperKeySecret.key_id == key_id,
                OpenApiTenantSuperKeySecret.status == "active",
            ).limit(1)
        )
        return result.scalar_one_or_none()

    async def next_version(self, key_id: str) -> int:
        result = await self.session.execute(
            select(func.max(OpenApiTenantSuperKeySecret.version)).where(
                OpenApiTenantSuperKeySecret.key_id == key_id
            )
        )
        current = result.scalar_one_or_none()
        return int(current or 0) + 1

    async def add(
        self, row: OpenApiTenantSuperKeySecret
    ) -> OpenApiTenantSuperKeySecret:
        self.session.add(row)
        await self.session.flush()
        return row

    async def update_secret(self, row: OpenApiTenantSuperKeySecret, **fields):
        for field, value in fields.items():
            setattr(row, field, value)
        await self.session.flush()
        return row


__all__ = [
    "OpenApiTenantSuperKeyRepository",
    "OpenApiTenantSuperKeySecretRepository",
]
