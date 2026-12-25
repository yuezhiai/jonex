"""开放 API 一次性确认令牌（IntentToken）自助签发。

只负责签发流程：校验目标动作与动态动作权限、校验 Key 所属空间、写入 Redis
并记录审计。资源/空间/密级校验仍由目标动作执行时完成，这里只做动作级权限。

安全口径：

* 目标动作必须属于 ``INTENT_REQUIRED_ACTIONS``（7 个强制动作），否则 400；
* 权限按目标动作的权限码动态校验，不新增权限项；
* ``tenant_id`` / ``key_id`` / ``key_space_id`` 只取自可信要求上下文与认证
  租户，绝不从请求体读取；
* 签发存储异常按 503 失败，绝不返回半成品令牌；
* 审计只记 ``jti`` 与目标动作，绝不记录 payload 内容或令牌原文。
"""
from __future__ import annotations

import logging
from typing import Any

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.audit import schedule_emit
from jonex_core.common.audit_enums import ResourceType
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_intent import (
    INTENT_REQUIRED_ACTIONS,
    intent_payload_hash,
    intent_ttl_seconds,
    issue_intent_record,
)
from jonex_core.common.open_api_contract import RUNTIME_ACTION_SPECS
from jonex_core.common.open_api_permissions import permission_for_runtime_action
from jonex_core.common.open_api_runtime import (
    require_open_api_context,
    require_permission_code,
)
from jonex_core.common.open_api_space_scope import (
    is_super_admin_context,
    resolve_space_id_for_context,
)
from jonex_core.common.tenant import require_tenant

logger = logging.getLogger(__name__)


def _err(key: str, fallback: str) -> str:
    return translate(key, fallback=fallback)


def _grants(context: dict[str, Any]) -> dict[str, Any]:
    grants = context.get("open_api_grants")
    return grants if isinstance(grants, dict) else {}


def _target_action(data: dict[str, Any]) -> str:
    raw_action = data.get("action")
    if not isinstance(raw_action, str) or not raw_action.strip():
        raise InvalidParameterError(
            message=_err(
                "err.open_api.intent_action_required",
                "缺少目标动作 action",
            )
        )
    action = raw_action.strip()
    if action not in INTENT_REQUIRED_ACTIONS:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.intent_action_unsupported",
                "该目标动作不需要确认令牌",
            )
        )
    return action


def _target_permission(action: str, payload: dict[str, Any]) -> str:
    operation = payload.get("operation")
    permission_code = permission_for_runtime_action(
        action,
        operation=operation if isinstance(operation, str) else None,
    )
    if not isinstance(permission_code, str) or not permission_code:
        # 强制动作未映射权限码属于契约不一致：fail-closed，不放行签发。
        raise PermissionDeniedError(
            message=_err("err.open_api.scope_denied", "该开放 API Key 无权执行此操作"),
            details={"reason": "permission_dynamic", "action": action},
        )
    return permission_code


async def _require_key_space_active(tenant_id: str, key_space_id: str) -> None:
    from .space_permission_service import require_space_active

    try:
        await require_space_active(tenant_id, key_space_id)
    except PermissionDeniedError:
        raise ServiceUnavailableError(
            message=_err("err.open_api.space_disabled", "领域空间已停用")
        )


async def issue_intent(
    request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    """为指定目标动作签发一次性 IntentToken。"""
    tenant_id = require_tenant(request.tenant_id)
    context = require_open_api_context(request)
    grants = _grants(context)

    target_action = _target_action(data)

    payload = data.get("payload")
    if not isinstance(payload, dict):
        raise InvalidParameterError(
            message=_err(
                "err.open_api.intent_payload_invalid",
                "payload 必须是 JSON 对象，且与目标动作的请求数据一致",
            )
        )
    required_permission = _target_permission(target_action, payload)
    require_permission_code(grants, required_permission, action=target_action)

    key_id = str(context["open_api_key_id"])
    if is_super_admin_context(context):
        # 超管 Key 没有绑定空间：目标动作若需要空间（新能力面 / 任务执行 / 服务管理），
        # 或 payload 主动带了 space_id，就在签发前校验格式并确认空间属于本租户且启用。
        target_spec = RUNTIME_ACTION_SPECS.get(target_action)
        needs_space = (
            target_action == "open_api_manage_service"
            or bool(target_spec and "space_id" in target_spec.required_fields)
        )
        payload_space = payload.get("space_id")
        if needs_space or payload_space:
            key_space_id = resolve_space_id_for_context(context, payload_space)
            await _require_key_space_active(tenant_id, key_space_id)
    else:
        key_space_id = str(context["open_api_key_space_id"])
        await _require_key_space_active(tenant_id, key_space_id)

    ttl = intent_ttl_seconds()
    payload_hash = intent_payload_hash(payload)
    try:
        token, record = await issue_intent_record(
            tenant_id=tenant_id,
            key_id=key_id,
            action=target_action,
            payload_hash=payload_hash,
            ttl_seconds=ttl,
        )
    except Exception as exc:  # noqa: BLE001 - 签发存储异常 fail-closed 为 503
        # 只记录动作与异常类型，绝不记录令牌原文或 payload。
        logger.warning(
            "开放 API IntentToken 签发存储不可用: action=%s error=%s",
            target_action,
            type(exc).__name__,
        )
        raise ServiceUnavailableError(
            message=_err(
                "err.open_api.intent_store_unavailable",
                "确认令牌签发暂时不可用，请稍后重试",
            )
        )

    jti = record["jti"]
    expires_at = record["expires_at"]
    schedule_emit({
        "tenant_id": tenant_id,
        "log_type": "OPERATION",
        "action": "open_api_issue_intent",
        "outcome": "SUCCESS",
        "service_name": "knowledge_base",
        "resource": ResourceType.OPEN_API_KEY.value,
        "request_params": {
            "target_action": target_action,
            "intent_jti": jti,
            "expires_at": expires_at,
            "ttl_seconds": ttl,
        },
    })

    return {
        "intent_token": token,
        "action": target_action,
        "expires_at": expires_at,
        "ttl_seconds": ttl,
        "jti": jti,
    }


__all__ = ["issue_intent"]
