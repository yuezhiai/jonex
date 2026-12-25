"""租户级超管 API Key 生命周期领域服务。

不变量与契约：
* 每租户最多一张未撤销超管 Key（DB 部分唯一索引 + 服务层 409）；
* 明文只在创建/重置响应出现一次；库内只存 HMAC-SHA256 哈希与前 8 位前缀；
* 状态派生 ``revoked > expired > disabled > active``；
* 重置默认旧 secret 进入 retiring 宽限期（默认 7 天、上限 30 天），最多 1 active
  + 1 retiring；``immediate=True`` 或再次重置时旧 retiring 立即 retired；
* 管理动作审计 fail-closed（``emit_audit_strict`` 失败即抛出，由外层回滚）；
* 状态变更后主动失效 Sidecar 自省缓存（遍历新旧 secret 哈希）。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.business_domain.dtos.open_api_super_key_dto import (
    TenantSuperKeyCreateRequest,
    TenantSuperKeyCreateResponse,
    TenantSuperKeyGetResponse,
    TenantSuperKeyResetRequest,
    TenantSuperKeyResetResponse,
    TenantSuperKeyResponse,
    TenantSuperKeyUpdateRequest,
    TenantSuperKeyWarning,
)
from capabilities.business_domain.models.open_api_tenant_super_key import (
    DEFAULT_TTL_DAYS,
    DISABLED_REASON_MANUAL,
    KEY_KIND_TENANT_SUPER_ADMIN,
    SECRET_STATUS_ACTIVE,
    SECRET_STATUS_RETIRED,
    SECRET_STATUS_RETIRING,
    OpenApiTenantSuperKey,
    OpenApiTenantSuperKeySecret,
)
from capabilities.business_domain.repository.open_api_tenant_super_key_repository import (
    OpenApiTenantSuperKeyRepository,
    OpenApiTenantSuperKeySecretRepository,
)
from capabilities.business_domain.services.open_api_cache_invalidation import (
    invalidate_open_api_key_cache,
)
from capabilities.business_domain.services.open_api_super_key_audit import (
    build_super_key_audit_entry,
)
from jonex_core.common.audit import emit_audit_strict
from jonex_core.common.crypto import generate_open_api_super_key, hash_mcp_key
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceAlreadyExistsError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.tenant import require_tenant

logger = logging.getLogger(__name__)

DEFAULT_KEY_NAME = "租户超管 API Key"
_GRACE_ENV = "OPEN_API_SUPER_KEY_ROTATION_GRACE_DAYS"
_GRACE_MAX_DAYS = 30
_GRACE_DEFAULT_DAYS = 7
_EXPIRY_WARN_DAYS = 30
_UNUSED_WARN_DAYS = 90


def super_key_rotation_grace_days() -> int:
    """读取轮换宽限期天数（缺失 7；空串/非法按 0 立即失效，fail-closed；上限 30）。"""
    raw = os.getenv(_GRACE_ENV)
    if raw is None:
        return _GRACE_DEFAULT_DAYS
    text = raw.strip()
    if not text:
        return 0
    try:
        days = int(text)
    except (TypeError, ValueError):
        return 0
    if days <= 0:
        return 0
    return min(days, _GRACE_MAX_DAYS)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _compute_warnings(
    row: OpenApiTenantSuperKey, *, now: Optional[datetime] = None
) -> list[TenantSuperKeyWarning]:
    moment = now or _utcnow()
    warnings: list[TenantSuperKeyWarning] = []
    if row.expires_at is None:
        warnings.append(
            TenantSuperKeyWarning(
                code="never_expire",
                message="该 Key 永不过期，请定期复核用途与负责人",
            )
        )
    elif row.expires_at > moment and (row.expires_at - moment) <= timedelta(
        days=_EXPIRY_WARN_DAYS
    ):
        warnings.append(
            TenantSuperKeyWarning(
                code="expiring_soon",
                message="该 Key 将在 30 天内到期",
            )
        )
    last_active = row.last_used_at or row.created_at
    if (
        row.last_used_at is not None
        and (moment - row.last_used_at) >= timedelta(days=_UNUSED_WARN_DAYS)
    ):
        warnings.append(
            TenantSuperKeyWarning(
                code="unused_90d",
                message="该 Key 已超过 90 天未使用，请确认是否仍需要",
            )
        )
    return warnings


class OpenApiSuperKeyService:
    """超管 Key 管理面应用服务。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        key_repo: Optional[OpenApiTenantSuperKeyRepository] = None,
        secret_repo: Optional[OpenApiTenantSuperKeySecretRepository] = None,
    ):
        self.session = session
        self.key_repo = key_repo or OpenApiTenantSuperKeyRepository(session)
        self.secret_repo = secret_repo or OpenApiTenantSuperKeySecretRepository(
            session
        )

    # ---------------- 视图组装 ----------------

    def _build_response(
        self,
        row: OpenApiTenantSuperKey,
        secrets: Iterable[OpenApiTenantSuperKeySecret],
        *,
        can_manage: bool = True,
    ) -> TenantSuperKeyResponse:
        secret_list = list(secrets)
        active = next(
            (s for s in secret_list if s.status == SECRET_STATUS_ACTIVE),
            None,
        )
        retiring = next(
            (s for s in secret_list if s.status == SECRET_STATUS_RETIRING),
            None,
        )
        latest = secret_list[-1] if secret_list else None
        shown = active or latest
        now = _utcnow()
        return TenantSuperKeyResponse(
            id=row.id,
            key_kind=KEY_KIND_TENANT_SUPER_ADMIN,
            name=row.name or DEFAULT_KEY_NAME,
            note=row.note,
            key_prefix=(shown.key_prefix if shown else ""),
            status=OpenApiTenantSuperKey._derive_status(row, now=now),
            purpose=row.purpose,
            owner=row.owner,
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            expires_at=row.expires_at,
            disabled_at=row.disabled_at,
            disabled_reason=row.disabled_reason,
            revoked_at=row.revoked_at,
            revoked_by=row.revoked_by,
            last_used_at=row.last_used_at,
            secret_version=(shown.version if shown else 0),
            retiring_until=(retiring.retiring_until if retiring else None),
            can_manage=can_manage,
            warnings=_compute_warnings(row, now=now),
        )

    async def _response_for(
        self, row: OpenApiTenantSuperKey
    ) -> TenantSuperKeyResponse:
        secrets = await self.secret_repo.list_by_key(row.id)
        return self._build_response(row, secrets)

    # ---------------- 有效期治理 ----------------

    @staticmethod
    def _require_never_expire_confirmation(confirm_never_expire: bool) -> None:
        if not confirm_never_expire:
            raise InvalidParameterError(
                message="设为永不过期需要显式二次确认",
                details={
                    "field": "expires_at",
                    "reason": "never_expire_confirmation_required",
                },
            )

    @staticmethod
    def _require_never_expire_fields(
        purpose: Optional[str], owner: Optional[str]
    ) -> None:
        if not purpose or not owner:
            raise InvalidParameterError(
                message="设为永不过期必须填写用途与负责人",
                details={
                    "field": "purpose",
                    "reason": "never_expire_purpose_owner_required",
                },
            )

    @classmethod
    def _resolve_never_expire_policy(
        cls,
        *,
        confirm_never_expire: bool,
        purpose: Optional[str],
        owner: Optional[str],
    ) -> None:
        cls._require_never_expire_confirmation(confirm_never_expire)
        cls._require_never_expire_fields(purpose, owner)

    def _resolve_expiry_for_create(
        self, req: TenantSuperKeyCreateRequest, now: datetime
    ) -> Optional[datetime]:
        if "expires_at" not in req.__fields_set__:
            return now + timedelta(days=DEFAULT_TTL_DAYS)
        expires_at = _ensure_aware(req.expires_at)
        if expires_at is None:
            self._resolve_never_expire_policy(
                confirm_never_expire=req.confirm_never_expire,
                purpose=req.purpose,
                owner=req.owner,
            )
            return None
        if expires_at <= now:
            raise InvalidParameterError(
                message="expires_at 必须晚于当前时间",
                details={"field": "expires_at", "reason": "expires_at_in_past"},
            )
        return expires_at

    def _resolve_update_state(
        self,
        row: OpenApiTenantSuperKey,
        req: TenantSuperKeyUpdateRequest,
        now: datetime,
    ) -> tuple[Optional[datetime], Optional[str], Optional[str]]:
        """合并出更新后的最终状态，并按最终状态校验永不过期不变量。

        只有未提交的字段沿用 row 旧值；显式提交的空值不回退旧值。校验与写入
        共用这一份最终状态，避免「校验用旧值通过、写入却落空值」。
        """
        fields = req.__fields_set__
        purpose = req.purpose if "purpose" in fields else row.purpose
        owner = req.owner if "owner" in fields else row.owner
        if "expires_at" not in fields:
            expires_at = row.expires_at
        else:
            expires_at = _ensure_aware(req.expires_at)
            if expires_at is None:
                self._require_never_expire_confirmation(
                    req.confirm_never_expire
                )
            elif expires_at <= now:
                raise InvalidParameterError(
                    message="expires_at 必须晚于当前时间",
                    details={"field": "expires_at", "reason": "expires_at_in_past"},
                )
        if expires_at is None:
            self._require_never_expire_fields(purpose, owner)
        return expires_at, purpose, owner

    # ---------------- 审计 ----------------

    async def _audit(
        self,
        *,
        action: str,
        tenant_id: str,
        row: OpenApiTenantSuperKey,
        operator_username: str,
        operator_user_id: Optional[int],
        operator_role_codes: Optional[list[str]],
        actor_source: str,
        ip: Optional[str],
        request_params: Optional[dict[str, Any]] = None,
        key_prefix: Optional[str] = None,
    ) -> None:
        params: dict[str, Any] = {
            "name": row.name,
            "actor_role_codes": list(operator_role_codes or []),
        }
        if request_params:
            params.update(request_params)
        entry = build_super_key_audit_entry(
            action=action,
            tenant_id=tenant_id,
            outcome="SUCCESS",
            username=operator_username,
            ip=ip,
            actor_source=actor_source,
            actor_user_id=operator_user_id,
            actor_permissions=list(operator_role_codes or []),
            key_id=row.id,
            key_prefix=key_prefix,
            request_params=params,
        )
        await emit_audit_strict(entry, sync=True)

    @staticmethod
    async def _invalidate_hashes(
        secrets: Iterable[OpenApiTenantSuperKeySecret],
    ) -> None:
        seen: set[str] = set()
        for secret in secrets:
            key_hash = getattr(secret, "key_hash", None)
            if key_hash and key_hash not in seen:
                seen.add(key_hash)
                await invalidate_open_api_key_cache(key_hash)

    # ---------------- 用例 ----------------

    async def get_current(
        self, tenant_id: str, *, can_manage: bool = True
    ) -> Optional[TenantSuperKeyResponse]:
        tenant_id = require_tenant(tenant_id)
        row = await self.key_repo.get_current(tenant_id)
        if row is None:
            return None
        dto = await self._response_for(row)
        dto.can_manage = can_manage
        return dto

    async def create(
        self,
        tenant_id: str,
        req: TenantSuperKeyCreateRequest,
        *,
        operator_user_id: Optional[int] = None,
        operator_username: str = "",
        operator_role_codes: Optional[list[str]] = None,
        ip: Optional[str] = None,
        actor_source: str = "tenant_admin",
    ) -> TenantSuperKeyCreateResponse:
        tenant_id = require_tenant(tenant_id)
        if await self.key_repo.get_current(tenant_id) is not None:
            raise ResourceAlreadyExistsError(
                message="当前租户已存在未撤销的超管 API Key",
                details={"reason": "tenant_super_key_exists"},
            )
        now = _utcnow()
        expires_at = self._resolve_expiry_for_create(req, now)
        plaintext = generate_open_api_super_key()
        key_id = uuid.uuid4().hex
        row = OpenApiTenantSuperKey(
            id=key_id,
            tenant_id=tenant_id,
            name=req.name or DEFAULT_KEY_NAME,
            note=req.note,
            purpose=req.purpose,
            owner=req.owner,
            created_by=operator_username or "unknown",
            created_at=now,
            updated_by=operator_username or None,
            updated_at=now,
            expires_at=expires_at,
            is_deleted=0,
        )
        secret_row = OpenApiTenantSuperKeySecret(
            key_id=key_id,
            version=1,
            key_hash=hash_mcp_key(plaintext),
            key_prefix=plaintext[:8],
            status=SECRET_STATUS_ACTIVE,
            created_at=now,
            created_by=operator_username or "unknown",
        )
        try:
            await self.key_repo.create(row)
            await self.secret_repo.add(secret_row)
        except IntegrityError as exc:
            raise ResourceAlreadyExistsError(
                message="当前租户已存在未撤销的超管 API Key",
                details={"reason": "tenant_super_key_exists"},
            ) from exc

        await self._audit(
            action="tenant_super_admin_key.create",
            tenant_id=tenant_id,
            row=row,
            operator_username=operator_username or "unknown",
            operator_user_id=operator_user_id,
            operator_role_codes=operator_role_codes,
            actor_source=actor_source,
            ip=ip,
            request_params={
                "expires_at": expires_at.isoformat() if expires_at else None,
                "purpose": req.purpose,
                "owner": req.owner,
            },
            key_prefix=secret_row.key_prefix,
        )
        await self._invalidate_hashes([secret_row])
        dto = self._build_response(row, [secret_row])
        return TenantSuperKeyCreateResponse(key=dto, secret=plaintext)

    async def update(
        self,
        tenant_id: str,
        req: TenantSuperKeyUpdateRequest,
        *,
        operator_user_id: Optional[int] = None,
        operator_username: str = "",
        operator_role_codes: Optional[list[str]] = None,
        ip: Optional[str] = None,
        actor_source: str = "tenant_admin",
    ) -> TenantSuperKeyResponse:
        tenant_id = require_tenant(tenant_id)
        current = await self.key_repo.get_current(tenant_id)
        if current is None:
            raise ResourceNotFoundError(message="当前租户没有超管 API Key")
        row = await self.key_repo.get_by_id_locked(tenant_id, current.id) or current
        now = _utcnow()
        expires_at, purpose, owner = self._resolve_update_state(row, req, now)
        fields = req.__fields_set__
        updates: dict[str, Any] = {
            "expires_at": expires_at,
            "purpose": purpose,
            "owner": owner,
            "updated_by": operator_username or None,
            "updated_at": now,
        }
        if "name" in fields:
            updates["name"] = req.name or DEFAULT_KEY_NAME
        if "note" in fields:
            updates["note"] = req.note
        await self.key_repo.update_fields(row, **updates)
        secrets = await self.secret_repo.list_by_key(row.id)
        active = next((s for s in secrets if s.status == SECRET_STATUS_ACTIVE), None)
        await self._audit(
            action="tenant_super_admin_key.update",
            tenant_id=tenant_id,
            row=row,
            operator_username=operator_username or "unknown",
            operator_user_id=operator_user_id,
            operator_role_codes=operator_role_codes,
            actor_source=actor_source,
            ip=ip,
            request_params={
                "expires_at": expires_at.isoformat() if expires_at else None,
                "purpose": row.purpose,
                "owner": row.owner,
            },
            key_prefix=(active.key_prefix if active else (secrets[-1].key_prefix if secrets else "")),
        )
        await self._invalidate_hashes(secrets)
        return self._build_response(row, secrets)

    async def reset(
        self,
        tenant_id: str,
        req: TenantSuperKeyResetRequest,
        *,
        operator_user_id: Optional[int] = None,
        operator_username: str = "",
        operator_role_codes: Optional[list[str]] = None,
        ip: Optional[str] = None,
        actor_source: str = "tenant_admin",
    ) -> TenantSuperKeyResetResponse:
        tenant_id = require_tenant(tenant_id)
        current = await self.key_repo.get_current(tenant_id)
        if current is None:
            raise ResourceNotFoundError(message="当前租户没有超管 API Key")
        row = await self.key_repo.get_by_id_locked(tenant_id, current.id) or current
        now = _utcnow()
        secrets = await self.secret_repo.list_by_key(row.id)
        before_hashes = list(secrets)

        grace_days = super_key_rotation_grace_days()
        immediate = bool(req.immediate) or grace_days <= 0
        retiring_until: Optional[datetime] = None
        for secret in secrets:
            if secret.status == SECRET_STATUS_ACTIVE:
                if immediate:
                    await self.secret_repo.update_secret(
                        secret,
                        status=SECRET_STATUS_RETIRED,
                        retired_at=now,
                        retiring_until=None,
                    )
                else:
                    retiring_until = now + timedelta(days=grace_days)
                    await self.secret_repo.update_secret(
                        secret,
                        status=SECRET_STATUS_RETIRING,
                        retiring_until=retiring_until,
                    )
            elif secret.status == SECRET_STATUS_RETIRING:
                # 最多 2 个并存 secret：上一轮 retiring 立即退休
                await self.secret_repo.update_secret(
                    secret,
                    status=SECRET_STATUS_RETIRED,
                    retired_at=now,
                    retiring_until=None,
                )

        plaintext = generate_open_api_super_key()
        new_version = max((s.version for s in secrets), default=0) + 1
        new_secret = OpenApiTenantSuperKeySecret(
            key_id=row.id,
            version=new_version,
            key_hash=hash_mcp_key(plaintext),
            key_prefix=plaintext[:8],
            status=SECRET_STATUS_ACTIVE,
            created_at=now,
            created_by=operator_username or "unknown",
        )
        await self.secret_repo.add(new_secret)
        await self.key_repo.update_fields(
            row,
            updated_by=operator_username or None,
            updated_at=now,
        )
        all_secrets = await self.secret_repo.list_by_key(row.id)
        await self._audit(
            action="tenant_super_admin_key.reset",
            tenant_id=tenant_id,
            row=row,
            operator_username=operator_username or "unknown",
            operator_user_id=operator_user_id,
            operator_role_codes=operator_role_codes,
            actor_source=actor_source,
            ip=ip,
            request_params={
                "secret_version": new_version,
                "immediate": immediate,
                "retiring_until": (
                    retiring_until.isoformat() if retiring_until else None
                ),
            },
            key_prefix=new_secret.key_prefix,
        )
        await self._invalidate_hashes([*before_hashes, new_secret])
        dto = self._build_response(row, all_secrets)
        return TenantSuperKeyResetResponse(
            key=dto, secret=plaintext, retiring_until=retiring_until
        )

    async def toggle(
        self,
        tenant_id: str,
        enabled: bool,
        *,
        operator_user_id: Optional[int] = None,
        operator_username: str = "",
        operator_role_codes: Optional[list[str]] = None,
        ip: Optional[str] = None,
        actor_source: str = "tenant_admin",
    ) -> TenantSuperKeyResponse:
        tenant_id = require_tenant(tenant_id)
        current = await self.key_repo.get_current(tenant_id)
        if current is None:
            latest = await self.key_repo.get_latest(tenant_id)
            if latest is not None and latest.revoked_at is not None:
                raise ResourceConflictError(
                    message="超管 API Key 已撤销，不能启停",
                    details={"reason": "tenant_super_key_revoked"},
                )
            raise ResourceNotFoundError(message="当前租户没有超管 API Key")
        row = await self.key_repo.get_by_id_locked(tenant_id, current.id) or current
        now = _utcnow()
        if enabled:
            await self.key_repo.update_fields(
                row,
                disabled_at=None,
                disabled_reason=None,
                updated_by=operator_username or None,
                updated_at=now,
            )
            action = "tenant_super_admin_key.enable"
        else:
            await self.key_repo.update_fields(
                row,
                disabled_at=(row.disabled_at or now),
                disabled_reason=DISABLED_REASON_MANUAL,
                updated_by=operator_username or None,
                updated_at=now,
            )
            action = "tenant_super_admin_key.disable"
        secrets = await self.secret_repo.list_by_key(row.id)
        active = next((s for s in secrets if s.status == SECRET_STATUS_ACTIVE), None)
        await self._audit(
            action=action,
            tenant_id=tenant_id,
            row=row,
            operator_username=operator_username or "unknown",
            operator_user_id=operator_user_id,
            operator_role_codes=operator_role_codes,
            actor_source=actor_source,
            ip=ip,
            request_params={"enabled": bool(enabled)},
            key_prefix=(active.key_prefix if active else (secrets[-1].key_prefix if secrets else "")),
        )
        await self._invalidate_hashes(secrets)
        return self._build_response(row, secrets)

    async def revoke(
        self,
        tenant_id: str,
        *,
        operator_user_id: Optional[int] = None,
        operator_username: str = "",
        operator_role_codes: Optional[list[str]] = None,
        ip: Optional[str] = None,
        actor_source: str = "tenant_admin",
    ) -> TenantSuperKeyResponse:
        tenant_id = require_tenant(tenant_id)
        current = await self.key_repo.get_current(tenant_id)
        if current is None:
            latest = await self.key_repo.get_latest(tenant_id)
            if latest is not None and latest.revoked_at is not None:
                return await self._response_for(latest)
            raise ResourceNotFoundError(message="当前租户没有超管 API Key")
        row = await self.key_repo.get_by_id_locked(tenant_id, current.id) or current
        now = _utcnow()
        await self.key_repo.update_fields(
            row,
            revoked_at=now,
            revoked_by=operator_username or "unknown",
            updated_by=operator_username or None,
            updated_at=now,
        )
        secrets = await self.secret_repo.list_by_key(row.id)
        for secret in secrets:
            if secret.status in (SECRET_STATUS_ACTIVE, SECRET_STATUS_RETIRING):
                await self.secret_repo.update_secret(
                    secret,
                    status=SECRET_STATUS_RETIRED,
                    retired_at=now,
                    retiring_until=None,
                )
        active = next((s for s in secrets if s.status == SECRET_STATUS_ACTIVE), None)
        prefix = active.key_prefix if active else (secrets[-1].key_prefix if secrets else "")
        await self._audit(
            action="tenant_super_admin_key.revoke",
            tenant_id=tenant_id,
            row=row,
            operator_username=operator_username or "unknown",
            operator_user_id=operator_user_id,
            operator_role_codes=operator_role_codes,
            actor_source=actor_source,
            ip=ip,
            request_params={"revoked": True},
            key_prefix=prefix,
        )
        await self._invalidate_hashes(secrets)
        return self._build_response(row, secrets)


__all__ = [
    "OpenApiSuperKeyService",
    "super_key_rotation_grace_days",
]
