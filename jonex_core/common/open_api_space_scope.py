"""开放 API 空间作用域解析与校验（超管 Key / 普通 Key 统一约定）。

约定：新能力面路径必须显式携带 ``space_id``；
既有 ``/services/{service_id}/...`` 对超管 Key 由 ``service_id`` 实时解析所在空间。
所有判定 fail-closed：格式白名单用 ``fullmatch``，跨空间/缺失一律拒绝。
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Optional

from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ResourceNotFoundError,
)

KEY_KIND_NORMAL = "normal"
KEY_KIND_TENANT_SUPER_ADMIN = "tenant_super_admin"
_VALID_KEY_KINDS = frozenset({KEY_KIND_NORMAL, KEY_KIND_TENANT_SUPER_ADMIN})

#: 空间标识格式白名单（路径参数先格式校验再查库；拒绝 ``..``/``?``/``#``/``%``/空白/超长）。
SPACE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")
RESOURCE_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}")


def validate_space_id(value: Any, *, field: str = "space_id") -> str:
    """校验空间标识；不合法抛 ``InvalidParameterError``（400），不触达数据库。"""
    if not isinstance(value, str) or not SPACE_ID_PATTERN.fullmatch(value):
        raise InvalidParameterError(
            message=f"{field} 格式非法，需为 1-64 位字母、数字、下划线或连字符",
            details={"field": field, "reason": "invalid_space_id"},
        )
    return value


def validate_resource_id(value: Any, *, field: str) -> str:
    """校验路径资源标识（知识库/文档等）；不合法抛 400，不触达数据库。"""
    if not isinstance(value, str) or not RESOURCE_ID_PATTERN.fullmatch(value):
        raise InvalidParameterError(
            message=f"{field} 格式非法，需为 1-64 位字母、数字、下划线或连字符",
            details={"field": field, "reason": "invalid_resource_id"},
        )
    return value


def context_key_kind(context: Optional[Mapping[str, Any]]) -> str:
    """从可信 Sidecar 上下文解析 Key 类型；缺省按普通 Key（兼容旧 Sidecar）。"""
    if not isinstance(context, Mapping):
        return KEY_KIND_NORMAL
    raw = context.get("open_api_key_kind")
    if raw is None:
        return KEY_KIND_NORMAL
    if raw not in _VALID_KEY_KINDS:
        # 未知类型不得降级成普通 Key 或超管 Key，直接拒绝。
        raise PermissionDeniedError(
            message="开放 API 调用上下文无效",
            details={"reason": "key_kind_invalid"},
        )
    return str(raw)


def is_super_admin_context(context: Optional[Mapping[str, Any]]) -> bool:
    return context_key_kind(context) == KEY_KIND_TENANT_SUPER_ADMIN


def _bound_space(context: Mapping[str, Any]) -> str:
    bound = context.get("open_api_key_space_id")
    if not isinstance(bound, str) or not bound.strip():
        raise PermissionDeniedError(
            message="缺少开放 API 调用上下文",
            details={"reason": "key_space_missing"},
        )
    return bound.strip()


def resolve_space_id_for_context(
    context: Mapping[str, Any], requested_space_id: Optional[str] = None
) -> str:
    """解析本次请求生效的空间 ID。

    - 超管 Key：必须显式提供 ``requested_space_id``（格式校验），不依赖绑定空间；
    - 普通 Key：绑定空间必填；若额外提供 ``requested_space_id`` 必须一致。
    """
    if is_super_admin_context(context):
        if not requested_space_id:
            raise InvalidParameterError(
                message="缺少必填参数: space_id",
                details={"field": "space_id", "reason": "space_required"},
            )
        return validate_space_id(requested_space_id)
    bound = _bound_space(context)
    if requested_space_id:
        if requested_space_id != bound:
            raise ResourceNotFoundError(message="资源不存在")
    return bound


def resolve_service_space_for_context(
    context: Mapping[str, Any], service_space_id: Optional[str]
) -> str:
    """既有 ``/services/{service_id}`` 链路：普通 Key 校验一致；超管 Key 由服务确定空间。"""
    if is_super_admin_context(context):
        return validate_space_id(service_space_id)
    bound = _bound_space(context)
    if not service_space_id or service_space_id != bound:
        raise ResourceNotFoundError(message="领域服务不存在")
    return bound


__all__ = [
    "KEY_KIND_NORMAL",
    "KEY_KIND_TENANT_SUPER_ADMIN",
    "RESOURCE_ID_PATTERN",
    "SPACE_ID_PATTERN",
    "context_key_kind",
    "is_super_admin_context",
    "resolve_service_space_for_context",
    "resolve_space_id_for_context",
    "validate_resource_id",
    "validate_space_id",
]
