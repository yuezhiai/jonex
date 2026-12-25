"""platform 调用业务领域能力内部端点的客户端（开放 API Key 治理联动）。

开放 API Key 的数据与业务已迁到 ``business.business_domain.v1`` 能力（随 business-domain 容器部署），
platform 只在两处做下游联动：

- 用户停用 / 软删 / 角色变更后，标记其创建的开放 API Key 待复核；
- MCP 服务详情统计里的开放 API Key 已授权数量。

调用直连 ``BUSINESS_DOMAIN_URL`` 指向服务上的内部 REST 端点，使用内部
服务 JWT（``service_name=platform``）鉴权。基址解析四态收敛（缺失 / 显式空串 /
纯空白 / 非法）一律返回 ``None`` 并拒绝发起请求（fail-closed）；默认值由
``jonex_core.common.config.Settings.BUSINESS_DOMAIN_URL`` 提供。
"""
from __future__ import annotations

import os
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx

from jonex_core.common.config import get_config
from jonex_core.common.exceptions import (
    ServiceTimeoutError,
    ServiceUnavailableError,
    UpstreamServiceError,
)
from jonex_core.security.internal_auth import get_internal_auth

_INTERNAL_SERVICE_NAME = "platform"
_CONFIG_ATTR = "BUSINESS_DOMAIN_URL"
_INTERNAL_PREFIX = "/api/v1/business-domain/internal/open-api-keys"
_MARK_REVIEW_PATH = f"{_INTERNAL_PREFIX}:mark-review"
_COUNT_PATH = f"{_INTERNAL_PREFIX}:count"
_AUTHORIZED_SUMMARY_PATH = f"{_INTERNAL_PREFIX}:authorized-summary"
#: 治理联动是旁路动作，不能把平台用户管理 / 服务详情拖成长等待。
_REQUEST_TIMEOUT_SECONDS = 2.0
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_MISSING = object()


def _normalize_base_url(raw: Any) -> Optional[str]:
    """把候选地址归一化为可拼接内部路径的基址；非法或为空返回 ``None``。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = urlsplit(text)
        scheme = (parsed.scheme or "").lower()
        if scheme not in _ALLOWED_SCHEMES:
            return None
        netloc = parsed.netloc
        if not netloc or not parsed.hostname:
            return None
        _ = parsed.port  # 显式访问端口，触发非法端口（如 :abc / 越界）的 ValueError
    except ValueError:
        return None
    if any(ch.isspace() for ch in netloc):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    path = parsed.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def resolve_business_domain_url() -> Optional[str]:
    """解析业务领域能力基址（``scheme://host[:port][/path]``）。

    优先读 ``get_config().BUSINESS_DOMAIN_URL``；仅在该属性缺失时回落到
    同名环境变量（兼容配置对象尚未接入该字段的过渡环境）。属性存在时即使为
    空串也按「显式空串」处理，不回落环境变量，四态口径保持一致。
    """
    try:
        cfg = get_config()
    except Exception:  # noqa: BLE001 - 配置对象异常按未配置处理
        cfg = None
    raw = getattr(cfg, _CONFIG_ATTR, _MISSING) if cfg is not None else _MISSING
    if raw is _MISSING:
        raw = os.getenv(_CONFIG_ATTR)
    return _normalize_base_url(raw)


def _require_base_url() -> str:
    base_url = resolve_business_domain_url()
    if base_url:
        return base_url
    raise ServiceUnavailableError(
        message="业务领域能力地址未配置或非法，无法调用开放 API Key 内部端点",
        details={
            "config": _CONFIG_ATTR,
            "reason": "business_domain_url_unavailable",
        },
    )


def _auth_headers() -> dict[str, str]:
    token = get_internal_auth().generate_token(_INTERNAL_SERVICE_NAME)
    return {"Authorization": f"Bearer {token}"}


def _decode_success_data(response: httpx.Response, path: str) -> Any:
    """解包统一响应信封（``success_response``）并校验成功态。"""
    if response.status_code >= 400:
        raise UpstreamServiceError(
            message="业务领域能力内部端点返回错误状态",
            details={"path": path, "status_code": response.status_code},
        )
    try:
        body = response.json()
    except ValueError as exc:
        raise UpstreamServiceError(
            message="业务领域能力内部端点响应不是合法 JSON",
            details={"path": path, "status_code": response.status_code},
            cause=exc,
        ) from exc
    if (
        not isinstance(body, dict)
        or body.get("success") is not True
        or body.get("code") != 0
    ):
        raise UpstreamServiceError(
            message="业务领域能力内部端点返回非成功信封",
            details={
                "path": path,
                "status_code": response.status_code,
                "code": body.get("code") if isinstance(body, dict) else None,
            },
        )
    return body.get("data")


async def _request(
    method: str,
    path: str,
    *,
    json_body: Optional[dict[str, Any]] = None,
    params: Optional[dict[str, Any]] = None,
) -> Any:
    base_url = _require_base_url()
    url = f"{base_url}{path}"
    try:
        async with httpx.AsyncClient(timeout=_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.request(
                method,
                url,
                json=json_body,
                params=params,
                headers=_auth_headers(),
            )
    except httpx.TimeoutException as exc:
        raise ServiceTimeoutError(
            message="调用业务领域能力内部端点超时",
            details={"path": path},
            cause=exc,
        ) from exc
    except httpx.RequestError as exc:
        raise ServiceUnavailableError(
            message="调用业务领域能力内部端点失败",
            details={"path": path},
            cause=exc,
        ) from exc
    return _decode_success_data(response, path)


def _require_non_negative_int(data: Any, field: str, path: str) -> int:
    if not isinstance(data, dict):
        raise UpstreamServiceError(
            message="业务领域能力内部端点响应缺少数据对象",
            details={"path": path},
        )
    value = data.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise UpstreamServiceError(
            message="业务领域能力内部端点响应计数字段非法",
            details={"path": path, "field": field},
        )
    return value


async def mark_open_api_keys_for_review(tenant_id: str, username: str) -> Any:
    """把指定租户下该用户创建的开放 API Key 标记待复核。"""
    return await _request(
        "POST",
        _MARK_REVIEW_PATH,
        json_body={"tenant_id": tenant_id, "username": username},
    )


async def count_open_api_keys(tenant_id: str) -> int:
    """查询指定租户的开放 API Key 数量。"""
    data = await _request(
        "GET",
        _COUNT_PATH,
        params={"tenant_id": tenant_id},
    )
    return _require_non_negative_int(data, "count", _COUNT_PATH)


async def get_authorized_open_api_key_count(
    tenant_id: str, service_id: str
) -> int:
    """查询指定领域服务当前已授权的可用开放 API Key 数量。"""
    data = await _request(
        "POST",
        _AUTHORIZED_SUMMARY_PATH,
        json_body={"tenant_id": tenant_id, "service_id": service_id},
    )
    return _require_non_negative_int(
        data, "open_api_key_count", _AUTHORIZED_SUMMARY_PATH
    )


__all__ = [
    "count_open_api_keys",
    "get_authorized_open_api_key_count",
    "mark_open_api_keys_for_review",
    "resolve_business_domain_url",
]
