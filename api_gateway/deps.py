"""
Gateway 共享依赖 — 避免 main.py 与 routes/ 之间循环导入。
"""
from urllib.parse import quote

import httpx
from fastapi import Depends, Header, Request

from jonex_core.common.config import get_config
from jonex_core.common.exceptions import (
    MissingApiKeyError,
    PermissionDeniedError,
    get_exception_class,
    JonexException,
    CapabilityInvokeError,
)
from jonex_core.common.i18n import translate, transmit_locale_header

#: 开放 API Key 前缀（普通 yxa_ / 租户超管 yxs_）；带这些 Bearer 的请求属于开放运行时，不是用户登录态。
_OPEN_API_KEY_PREFIXES = ("yxa_", "yxs_")


async def _reject_open_api_key_platform(request: Request, authorization: str) -> None:
    """开放 Key 打管理面：转交 Sidecar 平台代理统一拒绝并写拒绝审计。

    管理路由在网关做了用户 JWT 认证门；开放 Key 不在用户 JWT 语义内，但也不该
    被误报成「Token 已过期」。这里复用 Sidecar ``/platform/*`` 的拒绝链路：它对
    开放 Key 在建连平台之前就返回 403 ``platform_not_allowed`` 并写
    ``open_api.access_denied`` 审计，不触达任何平台数据。
    """
    config = get_config()
    raw_path = request.url.path if request is not None else "/"
    rel = raw_path[len("/api/v1/"):] if raw_path.startswith("/api/v1/") else raw_path.lstrip("/")
    if rel.startswith("platform/"):
        rel = rel[len("platform/"):]
    encoded_path = "/".join(quote(segment, safe="") for segment in rel.split("/"))
    headers = {
        "X-API-Key": config.GATEWAY_API_KEY,
        "Authorization": authorization.strip(),
        "X-Request-ID": getattr(getattr(request, "state", None), "request_id", ""),
    }
    try:
        from api_gateway.client_ip import get_client_ip

        headers["X-Forwarded-For"] = get_client_ip(request)
    except Exception:  # noqa: BLE001 - 客户端 IP 仅用于审计，取不到不影响拒绝
        pass
    integration_name = request.headers.get("X-Integration-Name") if request is not None else None
    if integration_name:
        headers["X-Integration-Name"] = integration_name
    transmit_locale_header(headers)
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.request(
            request.method,
            f"{config.SIDECAR_URL}/platform/{encoded_path}",
            headers=headers,
        )
    try:
        detail = resp.json()
    except Exception:  # noqa: BLE001
        detail = {"message": resp.text or f"平台服务错误: HTTP {resp.status_code}"}
    if isinstance(detail, dict) and "success" in detail:
        raise_from_capability_result({**detail, "details": detail.get("error_details")})
    raise_from_capability_result(
        {
            "code": resp.status_code,
            "message": detail.get("message", f"平台服务错误: HTTP {resp.status_code}"),
        }
    )


async def require_auth_header(
    authorization: str = Header(None),
    request: Request = None,
) -> str:
    """认证门：校验 Authorization 的**签名**，不只检查前缀。

    历史实现只检查 ``Bearer `` 前缀，``Bearer x`` 也能放行；Sidecar 随后走
    API Key 认证、user_id 为空，能力层的分级守卫（依赖真实用户身份）整段跳过。
    这里在网关入口完成验签，让所有 invoke 路由拿到确定的用户身份。

    * 缺头 / 非 Bearer / 空 token → 401；
    * ``jonex_test_*`` 仍受 ``require_test_token_allowed()`` 的环境门控；
    * 开放 API Key（``yxa_`` / ``yxs_``）不是用户登录态：按平台面拒绝 403
      ``platform_not_allowed``，并写拒绝审计；
    * 其余 token 走 ``UserAuth.decode_token``，验签失败/过期由它抛 401；
    * ``type`` 非 ``user``（如 refresh）不能当访问令牌。

    身份解析仍由 ``api_gateway.identity`` 独立完成；本依赖只做认证门。
    """
    if not authorization:
        raise MissingApiKeyError(message=translate("err.auth.missing_auth_header", fallback="缺少 Authorization 请求头"))
    if not authorization.startswith("Bearer "):
        raise MissingApiKeyError(
            message=translate("err.auth.invalid_auth_format", fallback="Authorization 格式无效，请使用: Bearer <token>")
        )
    token = authorization[7:].strip()
    if not token:
        raise MissingApiKeyError(
            message=translate("err.auth.empty_bearer_token", fallback="Authorization 令牌为空")
        )
    if token.startswith(_OPEN_API_KEY_PREFIXES):
        if request is None:
            raise PermissionDeniedError(
                message=translate(
                    "err.open_api.platform_not_allowed",
                    fallback="该开放 API Key 无权调用平台管理接口",
                ),
                details={"reason": "platform_not_allowed"},
            )
        await _reject_open_api_key_platform(request, authorization)
    if token.startswith("jonex_test_"):
        from jonex_core.common.tenant import require_test_token_allowed

        require_test_token_allowed()
        return authorization
    from jonex_core.security.user_auth import get_user_auth

    payload = get_user_auth().decode_token(token)
    if payload.get("type") != "user":
        raise MissingApiKeyError(
            message=translate("err.auth.user_token_required", fallback="需要用户访问令牌")
        )
    return authorization


def raise_from_capability_result(result: dict):
    """把下游能力信封错误重建为带真实 code/params 的异常，交全局 handler 翻译。

    下游若已用 code+params 抛出，Gateway 重建的异常带真实 code+params，
    经 handler -> error_response 命中模板翻译；若仍是历史显式原文，params 为空、原样返回不回归。
    """
    code = result.get("code", 2002)
    if isinstance(code, str):
        try:
            code = int(code)
        except (ValueError, TypeError):
            code = 2002
    exc_cls = get_exception_class(code)
    if not issubclass(exc_cls, JonexException):
        exc_cls = CapabilityInvokeError
    raise exc_cls(
        message=result.get("message"),
        details=result.get("details") or None,
        params=result.get("params") or None,
        # 能力侧已声明的 key 原样沿用（同一语义跨能力一致）；老信封没有该字段时
        # 回落到异常类按 code 推导的默认 key。
        error_key=result.get("error_key") or None,
    )
