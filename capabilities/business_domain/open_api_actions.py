#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""开放 API Key 管理的 invoke action 处理器（随 ``business.business_domain.v1`` 能力承载）。

历史沿革：开放 API Key 管理最初在 platform 的 REST 路由，随后抽成独立能力，
现按部署约定并入 business-domain 容器（``business.business_domain.v1``）。
本模块只放 action 层的参数校验、身份还原、权限判定与处理器编排，
业务规则全部在 ``services/open_api_key_service.py`` 等 service 层。
"""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

import jwt

try:
    from pydantic.v1 import ValidationError
except ImportError:  # pragma: no cover
    from pydantic import ValidationError

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.config import get_config
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
)
from jonex_core.common.i18n import get_current_locale, translate
from jonex_core.security import permission as permission_module
from jonex_core.security.permission import get_impersonation_context
from jonex_core.security.step_up import (
    STEP_UP_MAX_AGE_ENV,
    step_up_max_age_seconds,
    verify_step_up_token,
)

from capabilities.business_domain.dtos.open_api_key_dto import (
    OpenApiKeyCreateRequest,
    OpenApiKeyCreateResponse,
    OpenApiKeyListResponse,
    OpenApiKeyRecreateRequest,
    OpenApiKeyReviewRequest,
    OpenApiKeyUpdateRequest,
)
from capabilities.business_domain.services.open_api_catalog import (
    OpenApiCatalogService,
)
from capabilities.business_domain.services.open_api_docs_service import (
    OpenApiDocsService,
)
from capabilities.business_domain.services.open_api_key_service import (
    OpenApiKeyService,
)
from capabilities.business_domain.services.open_api_permission_catalog import (
    OpenApiPermissionCatalogService,
)
from capabilities.business_domain.services.open_api_super_key_service import (
    OpenApiSuperKeyService,
)
from capabilities.business_domain.services.open_api_super_key_audit import (
    build_super_key_audit_entry,
)
from capabilities.business_domain.dtos.open_api_super_key_dto import (
    TenantSuperKeyCreateRequest,
    TenantSuperKeyGetResponse,
    TenantSuperKeyResetRequest,
    TenantSuperKeyToggleRequest,
    TenantSuperKeyUpdateRequest,
)

logger = logging.getLogger(__name__)

# 与 platform 原路由保持同一校验：用 fullmatch 而非 match（``$`` 允许末尾换行）。
KEY_ID_PATTERN = re.compile(r"[0-9a-f]{32}")

_PERM_VIEW = "openapi:key:view"
_PERM_MANAGE = "openapi:key:manage"
_PERM_GRANT = "openapi:key:grant"

#: action → (匹配模式, 所需权限码)。模式 ``all``：全部具备；``any``：任一具备。
#: 对应原 REST 路由的 ``require_permission(...)`` 依赖语义。
_ACTION_PERMISSIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "create_open_api_key": ("all", (_PERM_MANAGE, _PERM_GRANT)),
    "list_open_api_keys": ("all", (_PERM_VIEW,)),
    "get_open_api_key_quota": ("all", (_PERM_VIEW,)),
    "get_open_api_authorized_key_summary": ("all", (_PERM_VIEW,)),
    "get_open_api_key": ("all", (_PERM_VIEW,)),
    "update_open_api_key": ("all", (_PERM_MANAGE, _PERM_GRANT)),
    "toggle_open_api_key": ("all", (_PERM_MANAGE,)),
    "revoke_open_api_key": ("all", (_PERM_MANAGE,)),
    "recreate_open_api_key": ("all", (_PERM_MANAGE,)),
    "review_open_api_key": ("all", (_PERM_MANAGE, _PERM_GRANT)),
    "get_open_api_catalog": ("any", (_PERM_VIEW, _PERM_MANAGE, _PERM_GRANT)),
    "get_open_api_docs": ("all", (_PERM_VIEW,)),
    "get_open_api_permissions_catalog": ("all", (_PERM_VIEW,)),
    # 租户超管 Key 管理不走平台权限码，由 handler 内 _require_super_key_manager
    # 校验精确租户管理员身份与步进认证，这里显式登记以保持入口白名单完整。
    "get_tenant_super_admin_key": ("super_key_manager", ()),
    "create_tenant_super_admin_key": ("super_key_manager", ()),
    "update_tenant_super_admin_key": ("super_key_manager", ()),
    "reset_tenant_super_admin_key": ("super_key_manager", ()),
    "toggle_tenant_super_admin_key": ("super_key_manager", ()),
    "revoke_tenant_super_admin_key": ("super_key_manager", ()),
}

#: 透传上下文里的原始 Authorization 头字段名（Gateway 可放在 data 或 context）。
_AUTHORIZATION_KEYS = ("authorization_header", "authorization", "Authorization")

#: 这些字段只用于能力层内部取身份，不能进入 DTO（DTO 为 extra=forbid）。
_INTERNAL_DATA_KEYS = frozenset(_AUTHORIZATION_KEYS) | frozenset(
    {"headers", "context"}
)


# ==================== 参数校验 ====================


def _validate_key_id(key_id: Any) -> str:
    if not isinstance(key_id, str) or not KEY_ID_PATTERN.fullmatch(key_id):
        raise InvalidParameterError(
            message=translate(
                "err.invalid_parameter",
                fallback=f"无效的 key_id 格式: {key_id}，需为 32 字符 hex 字符串",
            ),
            details={"key_id": key_id},
        )
    return key_id


def _optional_query_str(data: dict, field: str) -> Optional[str]:
    value = data.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidParameterError(
            message=f"参数 {field} 必须为字符串",
            details={"field": field, "reason": "not_string"},
        )
    return value


def _require_query_str(
    data: dict, field: str, *, max_length: int = 64
) -> str:
    value = data.get(field)
    if value is None:
        raise InvalidParameterError(
            message=f"缺少必填参数: {field}",
            details={"field": field, "reason": "required"},
        )
    if not isinstance(value, str) or not (1 <= len(value) <= max_length):
        raise InvalidParameterError(
            message=f"参数 {field} 长度必须在 1 到 {max_length} 之间",
            details={"field": field, "reason": "invalid_length"},
        )
    return value


def _from_request(model: Any, data: dict) -> Any:
    """请求报文 → DTO；pydantic 校验失败按「参数非法（1001）」返回。"""
    try:
        return model(**data)
    except ValidationError as exc:
        errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", ())),
                "message": err.get("msg", ""),
            }
            for err in exc.errors()
        ]
        summary = "；".join(f"{e['field']}: {e['message']}" for e in errors)
        raise InvalidParameterError(
            message=f"参数没通过校验：{summary}",
            details={"errors": errors},
        ) from exc


def _clean_data(data: dict) -> dict:
    return {
        key: value
        for key, value in data.items()
        if key not in _INTERNAL_DATA_KEYS
    }


def _extract_body(data: dict, *, allow_none: bool) -> Optional[dict]:
    """取请求体：兼容 ``data.body`` 嵌套与字段平铺两种形态。

    action 契约里 ``data`` 同时承载 ``key_id`` 与 body 字段，平铺时剔除
    ``key_id``，避免 DTO 的 ``extra=forbid`` 把它当非法字段。
    """
    if "body" in data:
        body = data.get("body")
        if body is None:
            if allow_none:
                return None
            raise InvalidParameterError(
                message="请求体不能为空",
                details={"field": "body", "reason": "required"},
            )
        if not isinstance(body, dict):
            raise InvalidParameterError(
                message="请求体必须为对象",
                details={"field": "body", "reason": "not_object"},
            )
        return {k: v for k, v in body.items() if k != "key_id"}
    body = {k: v for k, v in data.items() if k != "key_id"}
    if allow_none and not body:
        return None
    return body


# ==================== 身份与权限 ====================


def _request_context(request: CapabilityRequest) -> dict:
    ctx = getattr(request, "context", None)
    return ctx if isinstance(ctx, dict) else {}


def _identity_value(request: CapabilityRequest, name: str) -> Any:
    value = getattr(request, name, None)
    if value is not None:
        return value
    return _request_context(request).get(name)


def _impersonation_state(request: CapabilityRequest) -> tuple[bool, list[str]]:
    """模拟态判定：优先 /invoke 入口注入的 contextvar，其次请求上下文/属性。"""
    ctx = get_impersonation_context()
    if isinstance(ctx, dict) and ctx.get("impersonated"):
        return True, list(ctx.get("perms") or [])

    request_ctx = _request_context(request)
    impersonated = bool(
        getattr(request, "impersonated", False)
        or request_ctx.get("impersonated")
    )
    if not impersonated:
        return False, []
    perms = (
        getattr(request, "perms", None)
        or request_ctx.get("perms")
        or []
    )
    return True, list(perms)


def _is_test_admin(request: CapabilityRequest) -> bool:
    """测试 token（user_id=0 / role=admin，或无用户身份的本地调试通道）。"""
    uid = _identity_value(request, "user_id")
    role = _identity_value(request, "role")
    username = _identity_value(request, "username") or ""
    if uid is not None and str(uid) == "0":
        return role in (None, "", "admin") and (
            role == "admin" or username in ("", "test_token")
        )
    if uid in (None, "") and username in ("", "test_token"):
        return role in (None, "", "admin")
    return False


def _resolve_user_id(request: CapabilityRequest) -> Optional[int]:
    raw = _identity_value(request, "user_id")
    if raw in (None, ""):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise PermissionDeniedError(
            message="操作者身份缺少有效用户标识",
            details={"reason": "operator_invalid_subject"},
        )


async def require_open_api_action_permissions(
    request: CapabilityRequest, action: str
) -> None:
    """按原 REST ``require_permission`` 语义执行开放 API Key 管理权限校验。

    非开放 API 的 action 直接返回（business_domain 自己的 action 走
    ``capability._check_action_permission``）。
    """
    spec = _ACTION_PERMISSIONS.get(action)
    if spec is None:
        return
    mode, codes = spec
    if mode == "super_key_manager":
        return
    if _is_test_admin(request):
        return

    impersonated, perms = _impersonation_state(request)
    if impersonated:
        effective = set(perms)
    else:
        uid = _resolve_user_id(request)
        if uid is None:
            # 非测试身份却缺少有效 user_id：无法做权限判定，按 fail-closed 拒绝。
            raise PermissionDeniedError(
                message=translate(
                    "err.auth.insufficient_permission",
                    params={"required": ", ".join(codes)},
                    fallback=f"权限不足：需要权限 {', '.join(codes)}",
                ),
                details={"reason": "missing_user_identity"},
            )
        effective = await permission_module.get_user_permissions(
            request.tenant_id, uid
        )

    if mode == "any":
        allowed = bool(effective.intersection(codes))
    else:
        allowed = set(codes).issubset(effective)
    if allowed:
        return
    required = ", ".join(codes)
    raise PermissionDeniedError(
        message=translate(
            "err.auth.insufficient_permission",
            params={"required": required},
            fallback=f"权限不足：需要权限 {required}",
        )
    )


async def _can_manage_keys(request: CapabilityRequest) -> bool:
    """调用方是否具备 ``openapi:key:manage``（决定列表/详情可见范围）。"""
    if _is_test_admin(request):
        return True
    impersonated, perms = _impersonation_state(request)
    if impersonated:
        return _PERM_MANAGE in set(perms)
    uid = _resolve_user_id(request)
    if uid is None:
        return False
    effective = await permission_module.get_user_permissions(
        request.tenant_id, uid
    )
    return _PERM_MANAGE in effective


def _operator_user_id_or_deny(request: CapabilityRequest) -> Optional[int]:
    """授权汇总/目录操作者 id：测试 token 视为租户管理员，其余缺失即拒绝。"""
    if _is_test_admin(request):
        return None
    uid = _resolve_user_id(request)
    if uid is None:
        raise PermissionDeniedError(
            message="操作者身份缺少有效用户标识，拒绝查询开放 API 授权数据",
            details={"reason": "operator_invalid_subject"},
        )
    return uid


def _viewer_user_id(request: CapabilityRequest) -> Optional[int]:
    if _is_test_admin(request):
        return None
    return _resolve_user_id(request)


def _viewer_username(request: CapabilityRequest) -> Optional[str]:
    username = _identity_value(request, "username")
    return str(username) if username else None


# ==================== 租户超管 API Key 管理鉴权 ====================

_STEP_UP_ENV = "OPEN_API_SUPER_KEY_STEP_UP_MAX_AGE_SECONDS"
_STEP_UP_DEFAULT_SECONDS = 300


async def _resolve_super_key_identity(tenant_id: str) -> tuple[Optional[str], str]:
    """尽力解析租户当前超管 Key 标识，供拒绝审计补全；失败返回 ``(None, "")``。"""
    try:
        from capabilities.business_domain.models.open_api_tenant_super_key import (
            SECRET_STATUS_ACTIVE,
        )
        from capabilities.business_domain.repository.open_api_tenant_super_key_repository import (
            OpenApiTenantSuperKeyRepository,
            OpenApiTenantSuperKeySecretRepository,
        )

        async with get_db_session() as session:
            row = await OpenApiTenantSuperKeyRepository(session).get_current(
                tenant_id
            )
            if row is None:
                return None, ""
            secrets = await OpenApiTenantSuperKeySecretRepository(
                session
            ).list_by_key(row.id)
            active = next(
                (s for s in secrets if s.status == SECRET_STATUS_ACTIVE), None
            )
            shown = active or (secrets[-1] if secrets else None)
            return row.id, (shown.key_prefix if shown else "")
    except Exception:  # noqa: BLE001 - 标识补全失败不改变拒绝语义
        logger.warning("超管 API Key 拒绝审计补全 Key 标识失败")
        return None, ""


async def _audit_super_key_denied(
    request: CapabilityRequest,
    action: str,
    *,
    reason: str,
    key_id: Optional[str] = None,
    key_prefix: Optional[str] = None,
) -> None:
    """超管 Key 管理拒绝审计（尽力写入，不改变拒绝结果）。"""
    try:
        from jonex_core.common.audit import emit_audit

        if key_id is None:
            key_id, resolved_prefix = await _resolve_super_key_identity(
                request.tenant_id
            )
            if key_prefix is None:
                key_prefix = resolved_prefix
        snapshot = await _super_key_actor_snapshot(request)
        entry = build_super_key_audit_entry(
            action=action,
            tenant_id=request.tenant_id,
            outcome="FAILED",
            username=_identity_value(request, "username"),
            ip=getattr(request, "ip", None),
            actor_source=snapshot.get("actor_source", "system"),
            actor_user_id=snapshot.get("operator_user_id")
            or _identity_value(request, "user_id"),
            actor_permissions=snapshot.get("operator_permissions", []),
            key_id=key_id,
            key_prefix=key_prefix,
            request_params={"reason": reason},
        )
        await emit_audit(entry, sync=True)
    except Exception:  # noqa: BLE001 - 拒绝审计失败不改变拒绝语义
        logger.warning("超管 API Key 拒绝审计写入失败 action=%s", action)


async def _require_super_key_manager(
    request: CapabilityRequest,
) -> tuple[Optional[int], Optional[str]]:
    """超管 Key 管理面唯一准入判定：本租户精确 tenant:admin 且非模拟态。

    返回值 ``(user_id, username)``；测试 token（user_id=0）沿用现有调试通道豁免。
    """
    if _is_test_admin(request):
        return None, _identity_value(request, "username") or "test_token"

    impersonated, _perms = _impersonation_state(request)
    if impersonated:
        raise PermissionDeniedError(
            message="模拟态会话不得管理租户超管 API Key",
            details={"reason": "impersonation_forbidden"},
        )
    uid = _resolve_user_id(request)
    if uid is None:
        raise PermissionDeniedError(
            message="操作者身份缺少有效用户标识",
            details={"reason": "missing_user_identity"},
        )
    effective = await permission_module.get_user_permissions(
        request.tenant_id, uid
    )
    from jonex_core.common.tenant_admin import (
        PLATFORM_ADMIN_CODE,
        TENANT_ADMIN_CODE,
        is_exact_tenant_admin_codes,
    )

    if not is_exact_tenant_admin_codes(effective):
        raise PermissionDeniedError(
            message="仅本租户精确 tenant:admin 可管理租户超管 API Key",
            details={
                "reason": "tenant_admin_required",
                "required": TENANT_ADMIN_CODE,
                "excluded": PLATFORM_ADMIN_CODE,
            },
        )
    return uid, _identity_value(request, "username")


def _step_up_max_age_seconds() -> int:
    """步进认证窗口（秒），交给公共模块按缺失/空串/非法四态处理。"""
    return step_up_max_age_seconds()


def _parse_auth_issued_at(raw: Any) -> Optional[float]:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    return None


def _step_up_ok(request: CapabilityRequest) -> bool:
    """步进认证判定：测试 token 豁免；其余要求有效的短期步进认证凭证。

    只认 ``/auth/step-up`` 重新认证后签发的 ``step_up_token``（绑定租户与用户）；
    不再采信 access token 的 ``iat``，避免普通续期刷新绕过重新认证。
    """
    if _is_test_admin(request):
        return True
    max_age = _step_up_max_age_seconds()
    if max_age <= 0:
        return False
    context = _request_context(request)
    token = context.get("step_up_token")
    if not token:
        return False
    tenant_id = _identity_value(request, "tenant_id") or getattr(
        request, "tenant_id", None
    )
    user_id = _identity_value(request, "user_id")
    return verify_step_up_token(
        str(token), tenant_id=tenant_id, user_id=user_id
    )


async def _require_super_key_manager_and_step_up(
    request: CapabilityRequest, action: str
) -> tuple[Optional[int], Optional[str]]:
    """管理写动作前置：精确 tenant:admin + 步进认证；失败记审计并拒绝。"""
    try:
        uid, username = await _require_super_key_manager(request)
    except PermissionDeniedError as exc:
        reason = (exc.details or {}).get("reason", "access_denied")
        await _audit_super_key_denied(request, action, reason=reason)
        raise
    if not _step_up_ok(request):
        await _audit_super_key_denied(request, action, reason="step_up_required")
        raise PermissionDeniedError(
            message="该高危操作需要重新认证后再执行",
            details={"reason": "step_up_required", "action": action},
        )
    return uid, username


# ==================== Authorization 透传 ====================


def _find_authorization_header(
    request: CapabilityRequest, data: dict
) -> Optional[str]:
    for key in _AUTHORIZATION_KEYS:
        value = data.get(key)
        if value:
            return str(value)

    ctx = _request_context(request)
    for key in _AUTHORIZATION_KEYS:
        value = ctx.get(key)
        if value:
            return str(value)
    headers = ctx.get("headers")
    if isinstance(headers, dict):
        lowered = {str(k).lower(): v for k, v in headers.items()}
        value = lowered.get("authorization")
        if value:
            return str(value)
    return None


def _synthesize_authorization_header(request: CapabilityRequest) -> str:
    """在 /invoke 链路下重建服务层所需的操作者身份头。

    Sidecar 调能力服务时 ``Authorization`` 是内部服务 JWT，用户 JWT 不会透传；
    能力层已从可信 Sidecar 报文拿到 ``user_id`` / ``username``，这里把同一身份
    还原成服务层 ``decode_token`` 可解析的最短令牌，保持操作者署名、空间范围
    校验与测试 token 语义不变。若调用方显式透传了原始 Authorization 头，则优先
    使用原始头（见 :func:`_find_authorization_header`）。
    """
    uid = _identity_value(request, "user_id")
    if uid not in (None, "") and str(uid) != "0":
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            uid_int = None
        if uid_int is not None:
            username = _identity_value(request, "username") or "unknown"
            now = datetime.now(timezone.utc)
            config = get_config()
            payload = {
                "sub": str(uid_int),
                "tenant_id": request.tenant_id,
                "username": str(username),
                "role": "user",
                "type": "user",
                "iat": now,
                "exp": now + timedelta(minutes=5),
            }
            token = jwt.encode(
                payload, config.JWT_SECRET, algorithm=config.JWT_ALGORITHM
            )
            return f"Bearer {token}"

    # 无真实用户 id（测试 token / 内部链路）：与测试 token 头同口径。
    return f"Bearer jonex_test_{request.tenant_id}"


def _resolve_authorization_header(
    request: CapabilityRequest, data: dict
) -> str:
    explicit = _find_authorization_header(request, data)
    if explicit:
        return explicit
    return _synthesize_authorization_header(request)


# ==================== action handlers ====================


async def _create_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    req = _from_request(OpenApiKeyCreateRequest, cleaned)
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        result = await svc.create(
            request.tenant_id,
            req,
            authorization_header=header,
            ip=request.ip,
        )
        result["can_manage"] = await _can_manage_keys(request)
        return OpenApiKeyCreateResponse(**result).dict()


async def _list_open_api_keys(
    request: CapabilityRequest, data: dict
) -> dict:
    cleaned = _clean_data(data)
    space_id = _optional_query_str(cleaned, "space_id")
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        can_manage = await _can_manage_keys(request)
        items = await svc.list_all(
            request.tenant_id,
            viewer_username=_viewer_username(request),
            viewer_user_id=_viewer_user_id(request),
            can_manage=can_manage,
            space_id=space_id,
        )
        payload = [item.dict() for item in items]
        quota = await svc.get_quota(request.tenant_id)
        return OpenApiKeyListResponse(
            items=payload, total=len(payload), quota=quota
        ).dict()


async def _get_open_api_key_quota(
    request: CapabilityRequest, data: dict
) -> dict:
    cleaned = _clean_data(data)
    space_id = _optional_query_str(cleaned, "space_id")
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        return await svc.get_quota_summary(request.tenant_id, space_id)


async def _get_open_api_authorized_key_summary(
    request: CapabilityRequest, data: dict
) -> dict:
    cleaned = _clean_data(data)
    space_id = _require_query_str(cleaned, "space_id", max_length=64)
    service_id = _require_query_str(cleaned, "service_id", max_length=64)
    operator_user_id = _operator_user_id_or_deny(request)
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        return await svc.get_authorized_key_summary(
            request.tenant_id, operator_user_id, space_id, service_id
        )


async def _get_open_api_key(request: CapabilityRequest, data: dict) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    can_manage = await _can_manage_keys(request)
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        dto = await svc.get_by_id(
            request.tenant_id,
            key_id,
            authorization_header=header,
            viewer_username=_viewer_username(request),
            can_manage=can_manage,
        )
        dto.can_manage = can_manage
        return dto.dict()


async def _update_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    body = _extract_body(cleaned, allow_none=False) or {}
    req = _from_request(OpenApiKeyUpdateRequest, body)
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        result = await svc.update(
            request.tenant_id,
            key_id,
            req,
            authorization_header=header,
            ip=request.ip,
        )
        result.can_manage = await _can_manage_keys(request)
        return result.dict()


async def _toggle_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        result = await svc.toggle(
            request.tenant_id,
            key_id,
            authorization_header=header,
            ip=request.ip,
        )
        result.can_manage = await _can_manage_keys(request)
        return result.dict()


async def _revoke_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        return await svc.revoke(
            request.tenant_id,
            key_id,
            authorization_header=header,
            ip=request.ip,
        )


async def _recreate_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    body = _extract_body(cleaned, allow_none=True)
    req = (
        _from_request(OpenApiKeyRecreateRequest, body)
        if body is not None
        else None
    )
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        result = await svc.recreate(
            request.tenant_id,
            key_id,
            authorization_header=header,
            expires_at=req.expires_at if req else None,
            name=req.name if req else None,
            ip=request.ip,
        )
        result["can_manage"] = await _can_manage_keys(request)
        return OpenApiKeyCreateResponse(**result).dict()


async def _review_open_api_key(
    request: CapabilityRequest, data: dict
) -> dict:
    header = _resolve_authorization_header(request, data)
    cleaned = _clean_data(data)
    key_id = _validate_key_id(cleaned.get("key_id"))
    body = _extract_body(cleaned, allow_none=False) or {}
    req = _from_request(OpenApiKeyReviewRequest, body)
    # 只传请求里显式出现的授权字段：服务层用 sentinel 区分「未提交」与「显式 null」。
    review_kwargs = {}
    for field in ("permissions", "resource_permissions"):
        if field in req.__fields_set__:
            review_kwargs[field] = getattr(req, field)
    async with get_db_session() as session:
        svc = OpenApiKeyService(session)
        result = await svc.review(
            request.tenant_id,
            key_id,
            req.decision,
            authorization_header=header,
            ip=request.ip,
            **review_kwargs,
        )
        result.can_manage = await _can_manage_keys(request)
        return result.dict()


async def _get_open_api_catalog(
    request: CapabilityRequest, data: dict
) -> dict:
    cleaned = _clean_data(data)
    space_id = _require_query_str(cleaned, "space_id", max_length=64)
    operator_user_id = _operator_user_id_or_deny(request)
    async with get_db_session() as session:
        svc = OpenApiCatalogService(session)
        result = await svc.list_catalog(
            request.tenant_id, operator_user_id, space_id
        )
        return result.dict()


async def _get_open_api_docs(
    request: CapabilityRequest, data: dict
) -> dict:
    svc = OpenApiDocsService()
    return svc.get_document(locale=get_current_locale())


async def _get_open_api_permissions_catalog(
    request: CapabilityRequest, data: dict
) -> dict:
    svc = OpenApiPermissionCatalogService()
    return svc.build_catalog(locale=get_current_locale())


#: 开放 API Key 管理 action → handler；由 ``BusinessDomainCapability._build_dispatch`` 合并。
# ==================== 租户超管 API Key 管理处理器 ====================


def _super_key_operator(request: CapabilityRequest, username: Optional[str]) -> str:
    return str(username or _identity_value(request, "username") or "unknown")


async def _super_key_actor_snapshot(request: CapabilityRequest) -> dict:
    """从服务端登录态推导操作者来源与权限快照（不接受客户端自报）。

    取值：``impersonation``（模拟态）/ ``system``（测试通道或无人类身份）/
    ``platform_admin``（含 platform:admin 码，管理面随后会被精确 tenant:admin
    闸门拒绝，但拒绝审计要如实标注来源）/ ``tenant_admin``（持有 tenant:admin
    码）/ ``ordinary_user``（已登录但不具备管理员码）。
    """
    if _is_test_admin(request):
        return {
            "actor_source": "system",
            "operator_user_id": _identity_value(request, "user_id"),
            "operator_username": _identity_value(request, "username"),
            "operator_permissions": [],
        }
    impersonated, perms = _impersonation_state(request)
    if impersonated:
        return {
            "actor_source": "impersonation",
            "operator_user_id": _identity_value(request, "user_id"),
            "operator_username": _identity_value(request, "username"),
            "operator_permissions": sorted(str(code) for code in perms),
        }
    try:
        uid = _resolve_user_id(request)
    except PermissionDeniedError:
        uid = None
    if uid is None:
        return {
            "actor_source": "system",
            "operator_user_id": None,
            "operator_username": _identity_value(request, "username"),
            "operator_permissions": [],
        }
    effective = await permission_module.get_user_permissions(
        request.tenant_id, uid
    )
    codes = sorted(str(code) for code in (effective or set()))
    return {
        "actor_source": _classify_actor_source(effective),
        "operator_user_id": uid,
        "operator_username": _identity_value(request, "username"),
        "operator_permissions": codes,
    }


def _classify_actor_source(permissions: Any) -> str:
    """按实际权限码分类操作者来源；门禁与审计共用同一口径。"""
    from jonex_core.common.tenant_admin import (
        PLATFORM_ADMIN_CODE,
        TENANT_ADMIN_CODE,
    )

    codes = set(permissions or ())
    if PLATFORM_ADMIN_CODE in codes:
        return "platform_admin"
    if TENANT_ADMIN_CODE in codes:
        return "tenant_admin"
    return "ordinary_user"


async def _audit_super_key_read(
    request: CapabilityRequest, *, key_id: Optional[str], key_prefix: Optional[str]
) -> None:
    """管理面读取元数据审计（非严格，读取失败不阻塞查看）。"""
    try:
        from jonex_core.common.audit import emit_audit

        snapshot = await _super_key_actor_snapshot(request)
        entry = build_super_key_audit_entry(
            action="tenant_super_admin_key.read",
            tenant_id=request.tenant_id,
            outcome="SUCCESS",
            username=_identity_value(request, "username"),
            ip=getattr(request, "ip", None),
            actor_source=snapshot.get("actor_source", "system"),
            actor_user_id=snapshot.get("operator_user_id"),
            actor_permissions=snapshot.get("operator_permissions", []),
            key_id=key_id,
            key_prefix=key_prefix,
        )
        await emit_audit(entry, sync=False)
    except Exception:  # noqa: BLE001 - 读审计旁路失败不阻塞查询
        logger.warning("超管 API Key 读审计写入失败")


async def _get_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    try:
        await _require_super_key_manager(request)
    except PermissionDeniedError as exc:
        reason = (exc.details or {}).get("reason", "access_denied")
        await _audit_super_key_denied(
            request, "tenant_super_admin_key.access_denied", reason=reason
        )
        raise
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        dto = await svc.get_current(request.tenant_id)
    await _audit_super_key_read(
        request,
        key_id=(dto.id if dto else None),
        key_prefix=(dto.key_prefix if dto else None),
    )
    return TenantSuperKeyGetResponse(key=dto).dict()


async def _create_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    uid, username = await _require_super_key_manager_and_step_up(
        request, "tenant_super_admin_key.create"
    )
    actor = await _super_key_actor_snapshot(request)
    cleaned = _clean_data(data)
    body = _extract_body(cleaned, allow_none=True) or {}
    req = _from_request(TenantSuperKeyCreateRequest, body)
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        result = await svc.create(
            request.tenant_id,
            req,
            operator_user_id=uid,
            operator_username=_super_key_operator(request, username),
            operator_role_codes=actor["operator_permissions"],
            actor_source=actor["actor_source"],
            ip=request.ip,
        )
    return result.dict()


async def _update_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    uid, username = await _require_super_key_manager_and_step_up(
        request, "tenant_super_admin_key.update"
    )
    actor = await _super_key_actor_snapshot(request)
    cleaned = _clean_data(data)
    body = _extract_body(cleaned, allow_none=False)
    req = _from_request(TenantSuperKeyUpdateRequest, body)
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        result = await svc.update(
            request.tenant_id,
            req,
            operator_user_id=uid,
            operator_username=_super_key_operator(request, username),
            operator_role_codes=actor["operator_permissions"],
            actor_source=actor["actor_source"],
            ip=request.ip,
        )
    return result.dict()


async def _reset_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    uid, username = await _require_super_key_manager_and_step_up(
        request, "tenant_super_admin_key.reset"
    )
    actor = await _super_key_actor_snapshot(request)
    cleaned = _clean_data(data)
    body = _extract_body(cleaned, allow_none=True) or {}
    req = _from_request(TenantSuperKeyResetRequest, body)
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        result = await svc.reset(
            request.tenant_id,
            req,
            operator_user_id=uid,
            operator_username=_super_key_operator(request, username),
            operator_role_codes=actor["operator_permissions"],
            actor_source=actor["actor_source"],
            ip=request.ip,
        )
    return result.dict()


async def _toggle_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    uid, username = await _require_super_key_manager_and_step_up(
        request, "tenant_super_admin_key.toggle"
    )
    actor = await _super_key_actor_snapshot(request)
    cleaned = _clean_data(data)
    body = _extract_body(cleaned, allow_none=False)
    req = _from_request(TenantSuperKeyToggleRequest, body)
    if req.enabled:
        action = "tenant_super_admin_key.enable"
    else:
        action = "tenant_super_admin_key.disable"
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        result = await svc.toggle(
            request.tenant_id,
            req.enabled,
            operator_user_id=uid,
            operator_username=_super_key_operator(request, username),
            operator_role_codes=actor["operator_permissions"],
            actor_source=actor["actor_source"],
            ip=request.ip,
        )
    return result.dict()


async def _revoke_tenant_super_admin_key(
    request: CapabilityRequest, data: dict
) -> dict:
    uid, username = await _require_super_key_manager_and_step_up(
        request, "tenant_super_admin_key.revoke"
    )
    actor = await _super_key_actor_snapshot(request)
    async with get_db_session() as session:
        svc = OpenApiSuperKeyService(session)
        result = await svc.revoke(
            request.tenant_id,
            operator_user_id=uid,
            operator_username=_super_key_operator(request, username),
            operator_role_codes=actor["operator_permissions"],
            actor_source=actor["actor_source"],
            ip=request.ip,
        )
    return result.dict()


OPEN_API_ACTION_HANDLERS = {
    "create_open_api_key": _create_open_api_key,
    "list_open_api_keys": _list_open_api_keys,
    "get_open_api_key_quota": _get_open_api_key_quota,
    "get_open_api_authorized_key_summary": (
        _get_open_api_authorized_key_summary
    ),
    "get_open_api_key": _get_open_api_key,
    "update_open_api_key": _update_open_api_key,
    "toggle_open_api_key": _toggle_open_api_key,
    "revoke_open_api_key": _revoke_open_api_key,
    "recreate_open_api_key": _recreate_open_api_key,
    "review_open_api_key": _review_open_api_key,
    "get_open_api_catalog": _get_open_api_catalog,
    "get_open_api_docs": _get_open_api_docs,
    "get_open_api_permissions_catalog": (
        _get_open_api_permissions_catalog
    ),
    "get_tenant_super_admin_key": _get_tenant_super_admin_key,
    "create_tenant_super_admin_key": _create_tenant_super_admin_key,
    "update_tenant_super_admin_key": _update_tenant_super_admin_key,
    "reset_tenant_super_admin_key": _reset_tenant_super_admin_key,
    "toggle_tenant_super_admin_key": _toggle_tenant_super_admin_key,
    "revoke_tenant_super_admin_key": _revoke_tenant_super_admin_key,
}

__all__ = [
    "KEY_ID_PATTERN",
    "OPEN_API_ACTION_HANDLERS",
    "_ACTION_PERMISSIONS",
    "_validate_key_id",
    "_require_super_key_manager",
    "_step_up_ok",
    "require_open_api_action_permissions",
]
