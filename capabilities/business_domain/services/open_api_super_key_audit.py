"""超管 API Key 审计动作注册表与统一构建器。

所有超管 Key 审计（成功、读、拒绝、自动停用）共用同一张动作表和同一个构建
函数，保证 ``resource_id/key_id/key_prefix``、``actor_*``、``risk_tags`` 字段
不会因写入路径不同而缺失。新增超管 Key 审计动作必须先在此登记。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional


@dataclass(frozen=True)
class SuperKeyAuditActionSpec:
    high_risk: bool
    risk_tags: tuple[str, ...] = ()


SUPER_KEY_AUDIT_SPECS: dict[str, SuperKeyAuditActionSpec] = {
    "tenant_super_admin_key.create": SuperKeyAuditActionSpec(
        True, ("super_key_create",)
    ),
    "tenant_super_admin_key.read": SuperKeyAuditActionSpec(False),
    "tenant_super_admin_key.update": SuperKeyAuditActionSpec(
        True, ("super_key_update",)
    ),
    "tenant_super_admin_key.reset": SuperKeyAuditActionSpec(
        True, ("super_key_reset",)
    ),
    "tenant_super_admin_key.enable": SuperKeyAuditActionSpec(
        True, ("super_key_enable",)
    ),
    "tenant_super_admin_key.disable": SuperKeyAuditActionSpec(
        True, ("super_key_disable",)
    ),
    # toggle 只出现在鉴权/步进认证失败的拒绝审计中；成功审计按实际方向记
    # enable / disable。
    "tenant_super_admin_key.toggle": SuperKeyAuditActionSpec(
        True, ("super_key_toggle",)
    ),
    "tenant_super_admin_key.revoke": SuperKeyAuditActionSpec(
        True, ("super_key_revoke",)
    ),
    "tenant_super_admin_key.auto_disable": SuperKeyAuditActionSpec(
        True, ("super_key_auto_disable",)
    ),
    "tenant_super_admin_key.access_denied": SuperKeyAuditActionSpec(
        True, ("super_key_access_denied",)
    ),
}

ALL_SUPER_KEY_AUDIT_ACTIONS: frozenset[str] = frozenset(
    SUPER_KEY_AUDIT_SPECS
)
HIGH_RISK_SUPER_KEY_AUDIT_ACTIONS: frozenset[str] = frozenset(
    action for action, spec in SUPER_KEY_AUDIT_SPECS.items() if spec.high_risk
)


def build_super_key_audit_entry(
    *,
    action: str,
    tenant_id: str,
    outcome: str,
    username: Optional[str],
    ip: Optional[str],
    actor_source: str,
    actor_user_id: Optional[int] = None,
    actor_permissions: Optional[list[str]] = None,
    key_id: Optional[str] = None,
    key_prefix: Optional[str] = None,
    request_params: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """构建超管 Key 审计条目；未登记动作直接抛 ``KeyError``（fail-closed）。"""
    spec = SUPER_KEY_AUDIT_SPECS[action]
    params: dict[str, Any] = {
        "key_prefix": key_prefix or "",
    }
    if request_params:
        params.update(request_params)
    params["key_prefix"] = key_prefix or ""
    params["actor_user_id"] = actor_user_id
    params["actor_permissions"] = list(actor_permissions or [])
    params["actor_source"] = actor_source
    if spec.risk_tags:
        params["risk_tags"] = list(spec.risk_tags)
    return {
        "tenant_id": tenant_id,
        "log_type": "OPEN_API_KEY",
        "action": action,
        "outcome": outcome,
        "service_name": "business_domain",
        "resource": "open_api_key",
        "resource_id": key_id,
        "username": username,
        "ip": ip,
        "request_params": params,
        "key_id": key_id,
        "key_prefix": key_prefix or "",
    }
