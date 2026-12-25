"""开放 API Key 自省 —— 外部认证链的唯一事实来源。

Sidecar 收到 ``Authorization: Bearer yxa_...`` 后没有数据库连接，必须由 platform
以内部调用换取身份。本模块只负责判定链的**前 6 步**，顺序固定、逐步短路：

1. 请求未携带 ``key_hash``                       → ``KEY_MISSING``
2. 哈希格式非法 / 库中不存在（含软删）            → ``KEY_INVALID``
3. ``revoked_at`` 非空                           → ``KEY_REVOKED``
4. ``expires_at`` 已过                           → ``KEY_EXPIRED``
5. ``disabled_at`` 非空                          → ``KEY_DISABLED``
6. 所属租户不可用（停用 / 软删 / 不存在）          → ``TENANT_DISABLED``
判定全部通过时 ``status="active"``。

租户可用性唯一口径由 ``jonex_core.common.tenant_status.is_tenant_active`` 提供
（``platform.tenants.is_deleted = 0 AND status = 1``）。查询失败时异常向上抛出，
由端点 / 上层 fail-closed，绝不当作可用放行；对外统一映射为 401 由 Sidecar 对
所有非 active 状态完成。

第 7–10 步（服务授权、操作级、资源级、空间一致性）属于开放运行时资源链路，
不在本模块 —— 自省只能回答「这个 Key 现在是否可用、它被授了什么」。

约束：
* **只按 ``key_hash`` 唯一索引单点查询**，不做任何前缀 / 模糊 / 全表匹配；
* 返回值只含判定所需摘要，**不返回哈希、不返回明文、不返回授权明细全文**；
  active 结果含 ``space_id``（Key 所属领域空间），供 Sidecar 做运行时空间隔离；
* 不做缓存 —— Redis 缓存（默认 5s，`OPEN_API_KEY_CACHE_TTL` 可配）、负结果短 TTL、自省失败 fail-closed 都在 Sidecar 侧。

"""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.business_domain.models.open_api_key import OpenApiKey
from capabilities.business_domain.models.open_api_tenant_super_key import (
    KEY_KIND_NORMAL,
    KEY_KIND_TENANT_SUPER_ADMIN,
    OpenApiTenantSuperKey,
    OpenApiTenantSuperKeySecret,
)
from capabilities.business_domain.repository.open_api_key_repository import (
    OpenApiKbGrantRepository,
    OpenApiKeyRepository,
    OpenApiPermissionRepository,
    OpenApiResourcePermissionRepository,
    OpenApiServiceGrantRepository,
)
from capabilities.business_domain.repository.open_api_tenant_super_key_repository import (
    OpenApiTenantSuperKeyRepository,
    OpenApiTenantSuperKeySecretRepository,
)
from capabilities.business_domain.services.open_api_resource_permissions import (
    MODEL_RESOURCE,
    add_custom_flags,
    rows_to_snapshot,
)
from capabilities.business_domain.services.open_api_super_key_audit import (
    build_super_key_audit_entry,
)
from jonex_core.common.open_api_contract import SUPER_KEY_PERMISSION_MODEL
from jonex_core.common.open_api_permissions import (
    PERMISSION_CODES,
    RUNTIME_COMPAT_PERMISSION_CODES,
    order_permission_codes,
)
from jonex_core.common.tenant_status import is_tenant_active

#: 判定结果码（Sidecar 按这些值映射外部错误码，不要改名）
KEY_MISSING = "KEY_MISSING"
KEY_INVALID = "KEY_INVALID"
KEY_REVOKED = "KEY_REVOKED"
KEY_EXPIRED = "KEY_EXPIRED"
KEY_DISABLED = "KEY_DISABLED"
TENANT_DISABLED = "TENANT_DISABLED"
#: 超管 Key 专用：租户当前不存在任何可用 tenant:admin 用户（对外统一 401）
TENANT_ADMIN_ABSENT = "TENANT_ADMIN_ABSENT"
STATUS_ACTIVE = "active"

#: ``hash_mcp_key()`` 产出的小写十六进制 HMAC-SHA256（64 字符）
#: 用 fullmatch 校验：``$`` 允许末尾换行，归一化后仍可能残留内部换行。
_KEY_HASH_PATTERN = re.compile(r"[0-9a-f]{64}")

_STATUS_TO_REASON = {
    "revoked": KEY_REVOKED,
    "expired": KEY_EXPIRED,
    "disabled": KEY_DISABLED,
}


def _denied(status: str) -> dict:
    """判定失败的统一形状：不泄露任何 Key 信息。"""
    return {"key_id": None, "tenant_id": None, "status": status, "grants": None}


def _build_grants(
    services: list[tuple[str, str]],
    kb_grants: list[tuple[str, str, int]],
    permissions: Optional[list[str]] = None,
    permissions_initialized: bool = True,
    permission_model: str = "legacy",
    resource_permissions: Optional[list[dict]] = None,
) -> dict:
    """授权摘要：服务档位 + 按服务分组的「知识库 → 是否可写」+ 接口权限。

    按服务分组而不是压平成 ``{kb: can_write}``：同一个 KB 可以在多个服务下
    出现且可写性不同，压平会让第 8 步资源级判定拿错档位。

    ``permissions`` 为有效接口权限集合（按目录顺序稳定排列）；缺省时按运行时
    兼容集合兜底。Sidecar 整块透传 ``grants``，因此新增字段无需改 Sidecar 代码。

    legacy 模型的输出形状保持不变（旧运行时按旧三字段判定）；resource 模型
    追加 ``permission_model`` 与完整 ``resource_permissions`` 快照（含派生
    ``custom``）。
    """
    knowledge_bases: dict[str, dict[str, dict]] = {}
    for service_id, kb_id, can_write in kb_grants:
        knowledge_bases.setdefault(service_id, {})[kb_id] = {
            "can_write": bool(can_write)
        }
    resolved_permissions = (
        list(RUNTIME_COMPAT_PERMISSION_CODES)
        if permissions is None
        else order_permission_codes(permissions)
    )
    payload = {
        "services": {service_id: level for service_id, level in services},
        "knowledge_bases": knowledge_bases,
        "permissions": resolved_permissions,
        "permissions_initialized": bool(permissions_initialized),
    }
    if permission_model == MODEL_RESOURCE:
        payload["permission_model"] = MODEL_RESOURCE
        payload["resource_permissions"] = add_custom_flags(
            resource_permissions or [], resolved_permissions
        )
    return payload


async def _introspect_super_key(
    session: AsyncSession, secret: OpenApiTenantSuperKeySecret
) -> dict:
    """超管 Key 判定链：secret 有效性 → 逻辑 Key 状态 → 租户可用 → 租户管理员存在。

    租户无可用 tenant:admin 时持久化自动停用（D6）：后续即便新管理员出现也保持
    disabled，直到管理员手动启用并记审计。
    """
    if not OpenApiTenantSuperKeySecret.is_usable(secret):
        return _denied(KEY_INVALID)
    key_repo = OpenApiTenantSuperKeyRepository(session)
    key = await key_repo.get_by_id_any(secret.key_id)
    if key is None or key.is_deleted:
        return _denied(KEY_INVALID)

    status = OpenApiTenantSuperKey._derive_status(key)
    if status != STATUS_ACTIVE:
        return _denied(_STATUS_TO_REASON.get(status, KEY_INVALID))

    if not await is_tenant_active(key.tenant_id, session=session):
        return _denied(TENANT_DISABLED)

    if not await key_repo.has_usable_tenant_admin(key.tenant_id):
        await key_repo.mark_auto_disabled(key)
        try:
            from jonex_core.common.audit import emit_audit

            await emit_audit(
                build_super_key_audit_entry(
                    action="tenant_super_admin_key.auto_disable",
                    tenant_id=key.tenant_id,
                    outcome="SUCCESS",
                    username="system",
                    ip=None,
                    actor_source="system",
                    key_id=key.id,
                    key_prefix=secret.key_prefix,
                    request_params={"reason": TENANT_ADMIN_ABSENT},
                ),
                sync=False,
            )
        except Exception:  # noqa: BLE001 - 自动停用已生效，审计旁路失败不改变判定
            pass
        return _denied(TENANT_ADMIN_ABSENT)

    return {
        "key_id": key.id,
        "tenant_id": key.tenant_id,
        "key_kind": KEY_KIND_TENANT_SUPER_ADMIN,
        "is_tenant_super_admin": True,
        # 超管 Key 不绑定单一空间：由请求路径/服务实时确定空间。
        "space_id": None,
        "status": STATUS_ACTIVE,
        "grants": {
            "services": {},
            "knowledge_bases": {},
            "permissions": order_permission_codes(PERMISSION_CODES),
            "permissions_initialized": True,
            "permission_model": SUPER_KEY_PERMISSION_MODEL,
        },
    }


async def introspect_api_key(session: AsyncSession, key_hash: Optional[str]) -> dict:
    """按哈希自省开放 API Key；任意一步不通过即短路返回判定结果。

    判定链前 6 步：MISSING → INVALID → REVOKED → EXPIRED → DISABLED →
    TENANT_DISABLED（Key 自身状态非 active 时短路，不再查询租户）。

    输入为空 / 格式非法属于调用方错误，同样以结构化结果返回而不是抛异常：
    Sidecar 需要把 6 种原因统一映射成对外错误码，异常会把「已撤销」和
    「服务内部故障」混成同一条 500。租户状态查询失败不在此处 catch，
    异常向上抛出由上层 fail-closed（Sidecar 对非 2xx / 超时返回 503，绝不放行）。
    """
    if not key_hash or not key_hash.strip():
        return _denied(KEY_MISSING)

    normalized = key_hash.strip().lower()
    if not _KEY_HASH_PATTERN.fullmatch(normalized):
        return _denied(KEY_INVALID)

    # 超管 Key 独立表按 secret 哈希单点命中；前缀虽不同，但自省只拿到哈希，
    # 因此先查超管 secret 表，未命中再走普通 Key 表。
    super_secret = await OpenApiTenantSuperKeySecretRepository(
        session
    ).get_by_key_hash(normalized)
    if super_secret is not None:
        return await _introspect_super_key(session, super_secret)

    key = await OpenApiKeyRepository(session).get_by_key_hash(normalized)
    if key is None or key.is_deleted:
        return _denied(KEY_INVALID)

    status = OpenApiKey._derive_status(key)
    if status != STATUS_ACTIVE:
        return _denied(_STATUS_TO_REASON.get(status, KEY_INVALID))

    # 第 6 步：租户可用性（停用 / 软删 / 不存在一律拒绝）。
    # fail-closed：不 catch is_tenant_active 抛出的查询异常，让它向上传播由
    # 端点 / 上层按内部故障处理（Sidecar 非 2xx / 超时返回 503，不放行）。
    if not await is_tenant_active(key.tenant_id, session=session):
        return _denied(TENANT_DISABLED)

    services = await OpenApiServiceGrantRepository(session).get_grants(key.id)
    kb_grants = await OpenApiKbGrantRepository(session).get_grants(key.id)
    stored_permissions = await OpenApiPermissionRepository(session).get_permissions(
        key.id
    )
    initialized = bool(getattr(key, "permissions_initialized", False))
    effective = (
        order_permission_codes(stored_permissions)
        if initialized
        else list(RUNTIME_COMPAT_PERMISSION_CODES)
    )
    permission_model = getattr(key, "permission_model", None) or "legacy"
    resource_snapshot: Optional[list[dict]] = None
    if permission_model == MODEL_RESOURCE:
        resource_rows = await OpenApiResourcePermissionRepository(
            session
        ).get_permissions(key.id)
        resource_snapshot = rows_to_snapshot(resource_rows)
    return {
        "key_id": key.id,
        "tenant_id": key.tenant_id,
        "key_kind": KEY_KIND_NORMAL,
        "is_tenant_super_admin": False,
        # Key 所属领域空间：Sidecar 据此在运行时与资源当前空间比对，
        # 资源被迁出 Key 空间后授权快照即失效。
        "space_id": key.space_id,
        "status": STATUS_ACTIVE,
        "grants": _build_grants(
            services,
            kb_grants,
            effective,
            initialized,
            permission_model=permission_model,
            resource_permissions=resource_snapshot,
        ),
    }


__all__ = [
    "KEY_DISABLED",
    "KEY_EXPIRED",
    "KEY_INVALID",
    "KEY_MISSING",
    "KEY_REVOKED",
    "STATUS_ACTIVE",
    "TENANT_ADMIN_ABSENT",
    "TENANT_DISABLED",
    "introspect_api_key",
]
