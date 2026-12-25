"""租户级超管 API Key 领域模型。

两张表（DDL 见 ``deploy/postgres/update/20261223120000_open_api_tenant_super_keys.sql``）：

* ``OpenApiTenantSuperKey``        — 聚合根：每租户逻辑唯一一张未撤销超管 Key
* ``OpenApiTenantSuperKeySecret``  — 实体：secret 版本（active / retiring / retired）

状态全部为**派生/显式状态机**，时间一律 Python ``datetime.now(timezone.utc)``
（async ORM 禁 ``func.now()``，避免 MissingGreenlet）。
"""
from datetime import datetime, timezone

from sqlalchemy import Column, Index, Integer, String, TIMESTAMP, text

from jonex_core.common.database import Base

#: 自省/上下文中的 Key 类型取值
KEY_KIND_NORMAL = "normal"
KEY_KIND_TENANT_SUPER_ADMIN = "tenant_super_admin"

#: 审计与响应用的状态取值（revoked > expired > disabled > active）
STATUS_ACTIVE = "active"
STATUS_EXPIRED = "expired"
STATUS_DISABLED = "disabled"
STATUS_REVOKED = "revoked"

#: secret 版本状态
SECRET_STATUS_ACTIVE = "active"
SECRET_STATUS_RETIRING = "retiring"
SECRET_STATUS_RETIRED = "retired"

#: 停用原因
DISABLED_REASON_MANUAL = "manual"
DISABLED_REASON_NO_TENANT_ADMIN = "no_tenant_admin"

#: 默认有效期（不传 expires_at 时）
DEFAULT_TTL_DAYS = 365


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class OpenApiTenantSuperKey(Base):
    """租户超管 API Key（聚合根）。

    部分唯一索引保证每租户最多一张未撤销 Key：
    ``UNIQUE(tenant_id) WHERE revoked_at IS NULL AND is_deleted = 0``。
    """

    __tablename__ = "open_api_tenant_super_keys"
    __table_args__ = (
        Index(
            "uq_open_api_tenant_super_keys_tenant_active",
            "tenant_id",
            unique=True,
            postgresql_where=text("revoked_at IS NULL AND is_deleted = 0"),
        ),
        {"schema": "ecosystem_management"},
    )

    id = Column(String(64), primary_key=True)
    tenant_id = Column(String(64), nullable=False)
    name = Column(String(255), nullable=False, default="")
    note = Column(String(512), nullable=True)
    #: 永不过期治理字段（expires_at NULL 时必填）
    purpose = Column(String(255), nullable=True)
    owner = Column(String(128), nullable=True)
    created_by = Column(String(128), nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=_utcnow)
    updated_by = Column(String(128), nullable=True)
    updated_at = Column(TIMESTAMP(timezone=True), nullable=True)
    expires_at = Column(TIMESTAMP(timezone=True), nullable=True)
    disabled_at = Column(TIMESTAMP(timezone=True), nullable=True)
    disabled_reason = Column(String(32), nullable=True)
    revoked_at = Column(TIMESTAMP(timezone=True), nullable=True)
    revoked_by = Column(String(128), nullable=True)
    last_used_at = Column(TIMESTAMP(timezone=True), nullable=True)
    last_used_ip = Column(String(64), nullable=True)
    is_deleted = Column(Integer, nullable=False, default=0)

    @staticmethod
    def _derive_status(key, *, now: datetime | None = None) -> str:
        """派生 4 态：revoked > expired > disabled > active（与现役 Key 同优先级）。"""
        moment = now or _utcnow()
        if key.revoked_at:
            return STATUS_REVOKED
        if key.expires_at and key.expires_at <= moment:
            return STATUS_EXPIRED
        if key.disabled_at:
            return STATUS_DISABLED
        return STATUS_ACTIVE


class OpenApiTenantSuperKeySecret(Base):
    """超管 Key 的 secret 版本（最多 1 active + 1 retiring 并存）。"""

    __tablename__ = "open_api_tenant_super_key_secrets"
    __table_args__ = {"schema": "ecosystem_management"}

    key_id = Column(String(64), primary_key=True)
    version = Column(Integer, primary_key=True)
    key_hash = Column(String(64), nullable=False, unique=True)
    key_prefix = Column(String(32), nullable=False)
    status = Column(String(16), nullable=False, default=SECRET_STATUS_ACTIVE)
    created_at = Column(TIMESTAMP(timezone=True), nullable=False, default=_utcnow)
    created_by = Column(String(128), nullable=False)
    retiring_until = Column(TIMESTAMP(timezone=True), nullable=True)
    retired_at = Column(TIMESTAMP(timezone=True), nullable=True)

    @staticmethod
    def effective_status(
        secret, *, now: datetime | None = None
    ) -> str:
        """实时有效状态：retiring 到期即视为 retired（不依赖定时任务）。"""
        if secret.status == SECRET_STATUS_RETIRED or secret.retired_at:
            return SECRET_STATUS_RETIRED
        if secret.status == SECRET_STATUS_RETIRING:
            # 宽限期缺失 / 已到期一律视为 retired（fail-closed：不允许无期限并存）。
            if not secret.retiring_until:
                return SECRET_STATUS_RETIRED
            moment = now or _utcnow()
            if secret.retiring_until <= moment:
                return SECRET_STATUS_RETIRED
            return SECRET_STATUS_RETIRING
        return SECRET_STATUS_ACTIVE

    @staticmethod
    def is_usable(secret, *, now: datetime | None = None) -> bool:
        return OpenApiTenantSuperKeySecret.effective_status(
            secret, now=now
        ) in (SECRET_STATUS_ACTIVE, SECRET_STATUS_RETIRING)
