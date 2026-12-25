"""开放 API 运行时上下文与接口权限判定的公共内核。

知识库能力与任务中心能力都要按同一份规则解析 Sidecar 注入的开放上下文、
判定接口权限码；放在内核，避免各能力重复实现导致口径漂移。

四态约定（安全开关 fail-closed）：
- 缺失 / 空串 / 无法识别 → 默认开启权限强制；
- 只有显式 ``0/false/no/off`` 关闭，``1/true/yes/on`` 明确开启。
"""
from __future__ import annotations

import os
from typing import Any, Optional

from jonex_core.common.exceptions import PermissionDeniedError
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_contract import SUPER_KEY_PERMISSION_MODEL
from jonex_core.common.open_api_permissions import (
    PERMISSIONS_BY_CODE,
    RUNTIME_COMPAT_PERMISSION_CODES,
    permission_for_runtime_action,
)
from jonex_core.common.open_api_space_scope import (
    KEY_KIND_NORMAL,
    KEY_KIND_TENANT_SUPER_ADMIN,
    context_key_kind,
)

CONTEXT_SOURCE = "open_api"

_MODEL_LEGACY = "legacy"
_MODEL_RESOURCE = "resource"
_MODEL_SUPER = SUPER_KEY_PERMISSION_MODEL
_RESOURCE_TYPES = frozenset({"service", "knowledge_base"})

_PERMISSION_ENFORCE_ENV = "OPEN_API_PERMISSION_ENFORCE"
_PERMISSION_ENFORCE_FALSE = frozenset({"0", "false", "no", "off"})
_PERMISSION_ENFORCE_TRUE = frozenset({"1", "true", "yes", "on"})


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


def permission_enforcement_enabled() -> bool:
    """接口权限运行时强制是否启用；每次现读环境变量。"""
    raw = os.getenv(_PERMISSION_ENFORCE_ENV)
    if raw is None:
        return True
    text = raw.strip().lower()
    if not text:
        return True
    if text in _PERMISSION_ENFORCE_FALSE:
        return False
    if text in _PERMISSION_ENFORCE_TRUE:
        return True
    return True


def permission_model(grants: dict[str, Any]) -> str:
    """解析自省结果的权限模型；未知取值返回 ``invalid``（fail-closed）。"""
    if "permission_model" not in grants:
        return _MODEL_LEGACY
    raw = grants.get("permission_model")
    if raw in (_MODEL_LEGACY, _MODEL_RESOURCE, _MODEL_SUPER):
        return raw
    return "invalid"


def resource_snapshot_problem(grants: dict[str, Any]) -> Optional[str]:
    """校验 resource 模型 ``resource_permissions`` 的结构，返回问题码或 None。"""
    raw = grants.get("resource_permissions")
    if not isinstance(raw, list):
        return "resource_permissions_invalid"
    # 空快照合法：仅持有全局空间级权限（创建知识库/领域服务、任务等）的 Key
    # 没有资源节点；资源类动作仍由服务成员 / 知识库节点校验 fail-closed 拒绝。
    if not raw:
        return None
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            return "resource_snapshot_invalid"
        rtype = item.get("resource_type")
        if rtype not in _RESOURCE_TYPES:
            return "resource_snapshot_invalid"
        sid = item.get("service_id")
        kb_id = item.get("knowledge_base_id")
        if rtype == "service":
            if not isinstance(sid, str) or not sid.strip() or kb_id is not None:
                return "resource_snapshot_invalid"
            key = f"service:{sid}"
        elif rtype == "knowledge_base":
            if not isinstance(kb_id, str) or not kb_id.strip() or sid is not None:
                return "resource_snapshot_invalid"
            key = f"knowledge_base:{kb_id}"
        else:
            return "resource_snapshot_invalid"
        if key in seen:
            return "resource_snapshot_invalid"
        seen.add(key)
        perms = item.get("permissions")
        if (
            not isinstance(perms, list)
            or not perms
            or any(
                not isinstance(code, str) or code not in PERMISSIONS_BY_CODE
                for code in perms
            )
        ):
            return "resource_snapshot_invalid"
    return None


def effective_permissions(grants: dict[str, Any]) -> frozenset[str]:
    """解析有效接口权限集合（fail-closed）。"""
    if "permissions" not in grants:
        if permission_model(grants) == _MODEL_RESOURCE:
            return frozenset()
        return frozenset(RUNTIME_COMPAT_PERMISSION_CODES)
    raw = grants.get("permissions")
    if not isinstance(raw, list):
        return frozenset()
    return frozenset(item for item in raw if isinstance(item, str))


def require_permission_code(
    grants: dict[str, Any], required: str, *, action: str
) -> None:
    """按权限码做运行时接口权限闸门（动作级与 operation 记录级共用）。"""
    model = permission_model(grants)
    if model == "invalid":
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "permission_model_invalid", "action": action},
        )
    if model == _MODEL_RESOURCE:
        problem = resource_snapshot_problem(grants)
        if problem is not None:
            raise PermissionDeniedError(
                message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
                details={"reason": problem, "action": action},
            )
    if not permission_enforcement_enabled():
        return
    effective = effective_permissions(grants)
    if required in effective:
        return
    raise PermissionDeniedError(
        message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
        details={
            "reason": "permission_denied",
            "action": action,
            "required_permission": required,
        },
    )


def require_action_permission(
    grants: dict[str, Any], action: str, *, operation: Optional[str] = None
) -> None:
    """运行时接口权限闸门：权限先于资源 / 空间判定。"""
    try:
        required = permission_for_runtime_action(action, operation=operation)
    except KeyError:
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "permission_unknown_action", "action": action},
        )
    if required is None:
        # 动态权限动作必须由调用方解析目标动作后直接走 require_permission_code；
        # 误用本函数时 fail-closed，绝不把 None 当成「无需权限」。
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "permission_dynamic", "action": action},
        )
    require_permission_code(grants, required, action=action)


def require_open_api_context(request: Any) -> dict[str, Any]:
    """取出 Sidecar 构造的开放 API 上下文；缺失即拒绝（fail closed）。"""
    context = getattr(request, "context", None) or {}
    if context.get("source") != CONTEXT_SOURCE:
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    if not context.get("open_api_key_id"):
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    kind = context_key_kind(context)
    key_space_id = context.get("open_api_key_space_id")
    if kind == KEY_KIND_TENANT_SUPER_ADMIN:
        # 超管 Key 不绑定空间：space_id 必须为 null/空，实际空间由请求路径/服务确定。
        if key_space_id not in (None, ""):
            raise PermissionDeniedError(
                message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文"),
                details={"reason": "super_key_space_bound"},
            )
        return context
    if not isinstance(key_space_id, str) or not key_space_id.strip():
        raise PermissionDeniedError(
            message=_err("err.open_api.context_missing", "缺少开放 API 调用上下文")
        )
    return context


__all__ = [
    "CONTEXT_SOURCE",
    "KEY_KIND_NORMAL",
    "KEY_KIND_TENANT_SUPER_ADMIN",
    "effective_permissions",
    "permission_enforcement_enabled",
    "permission_model",
    "require_action_permission",
    "require_open_api_context",
    "require_permission_code",
    "resource_snapshot_problem",
]
