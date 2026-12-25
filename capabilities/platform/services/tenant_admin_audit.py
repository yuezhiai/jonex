"""租户管理员（tenant:admin）授予/撤销独立审计。

覆盖三条 RBAC 入口：用户→角色（set_roles）、角色→用户（set_users）、
角色→权限码（set_permissions）。仅在租户管理员身份发生实际变化时写入独立
动作 ``tenant_admin.grant`` / ``tenant_admin.revoke``，并携带操作者来源与
权限快照，供审计页高危告警展示。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

TENANT_ADMIN_GRANT_ACTION = "tenant_admin.grant"
TENANT_ADMIN_REVOKE_ACTION = "tenant_admin.revoke"

_PROFILE_FIELDS = (
    "actor_source",
    "operator_tenant_id",
    "operator_user_id",
    "operator_username",
    "impersonated",
    "original_tenant_id",
    "operator_is_platform_admin",
    "operator_permissions",
)


async def record_tenant_admin_change(
    session: AsyncSession,
    tenant_id: str,
    *,
    action: str,
    resource: str,
    resource_id: str | int,
    operator: Optional[Dict[str, Any]],
    details: Dict[str, Any],
) -> None:
    """写入租户管理员授予/撤销审计；写入失败向上抛出，由调用方事务回滚（fail-closed）。"""
    if action not in (TENANT_ADMIN_GRANT_ACTION, TENANT_ADMIN_REVOKE_ACTION):
        raise ValueError(f"unsupported tenant admin audit action: {action}")
    profile = operator or {}
    params: Dict[str, Any] = {"target_tenant_id": tenant_id, **details}
    if action == TENANT_ADMIN_GRANT_ACTION:
        risk_tags: list[str] = []
        target_user_ids: set = set()
        if details.get("target_user_id") is not None:
            target_user_ids.add(details["target_user_id"])
        for key in ("granted_user_ids", "affected_user_ids"):
            values = details.get(key)
            if isinstance(values, list):
                target_user_ids.update(values)
        operator_user_id = profile.get("operator_user_id")
        if operator_user_id is not None and operator_user_id in target_user_ids:
            risk_tags.append("self_grant")
        if profile.get("operator_is_platform_admin"):
            risk_tags.append("platform_admin_grant")
        if details.get("trigger") == "create_user":
            risk_tags.append("create_user_grant")
        if risk_tags:
            params["risk_tags"] = risk_tags
    for field in _PROFILE_FIELDS:
        value = profile.get(field)
        if value is not None:
            params[field] = value

    # 局部 import 避免与既有服务模块形成导入环。
    from capabilities.platform.services.audit_log_service import AuditLogService

    try:
        await AuditLogService(session).record(
            tenant_id=tenant_id,
            log_type="OPERATION",
            action=action,
            user_id=profile.get("operator_user_id"),
            username=profile.get("operator_username"),
            resource=resource,
            resource_id=str(resource_id),
            request_params=params,
            sync=True,
            strict=True,
        )
    except Exception:  # noqa: BLE001 - fail-closed：保留堆栈后向上抛出，回滚 RBAC 变更
        logger.exception(
            "租户管理员审计写入失败: action=%s tenant_id=%s resource=%s:%s",
            action,
            tenant_id,
            resource,
            resource_id,
        )
        raise


__all__ = [
    "TENANT_ADMIN_GRANT_ACTION",
    "TENANT_ADMIN_REVOKE_ACTION",
    "record_tenant_admin_change",
]
