"""短期步进认证凭证（高危管理写操作重新认证）。

用户在确认密码后由 platform 的 ``POST /auth/step-up`` 签发短期 JWT，
管理写请求通过 ``X-Step-Up-Token`` 携带到 Gateway → Sidecar → 能力服务。
凭证绑定租户与用户，有效期由 ``OPEN_API_SUPER_KEY_STEP_UP_MAX_AGE_SECONDS``
控制（缺失默认 300 秒；显式空串/非法/<=0 一律按 0 关闭，fail-closed）。
与 access token 的 ``iat`` 不同，续期 refresh 不会刷新本凭证。
"""
from __future__ import annotations

import os
import secrets
from datetime import datetime, timezone
from typing import Optional

import jwt

from jonex_core.common.config import get_config

STEP_UP_MAX_AGE_ENV = "OPEN_API_SUPER_KEY_STEP_UP_MAX_AGE_SECONDS"
STEP_UP_DEFAULT_SECONDS = 300
_STEP_UP_TOKEN_TYPE = "step_up"
_CLOCK_SKEW_SECONDS = 60


def step_up_max_age_seconds() -> int:
    """步进认证窗口（秒）：缺失默认 300；空串/非法/<=0 返回 0（fail-closed）。"""
    raw = os.getenv(STEP_UP_MAX_AGE_ENV)
    if raw is None:
        return STEP_UP_DEFAULT_SECONDS
    text = raw.strip()
    if not text:
        return 0
    try:
        value = int(text)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def create_step_up_token(
    *,
    user_id: int,
    tenant_id: str,
    ttl_seconds: Optional[int] = None,
) -> tuple[str, int]:
    """签发步进认证 token，返回 ``(token, ttl_seconds)``。"""
    ttl = step_up_max_age_seconds() if ttl_seconds is None else int(ttl_seconds)
    if ttl <= 0:
        raise ValueError("步进认证已关闭或有效期非法")
    if not tenant_id or not str(user_id):
        raise ValueError("步进认证缺少用户身份")
    now = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "sub": str(user_id),
        "tenant_id": tenant_id,
        "type": _STEP_UP_TOKEN_TYPE,
        "iat": now,
        "exp": now + ttl,
        "jti": secrets.token_hex(16),
    }
    token = jwt.encode(payload, get_config().JWT_SECRET, algorithm="HS256")
    return token, ttl


def verify_step_up_token(
    token: Optional[str],
    *,
    tenant_id: Optional[str],
    user_id: Optional[object],
) -> bool:
    """校验步进认证 token：类型、租户、用户与有效期任一不符即拒绝。"""
    if not token or not isinstance(token, str) or not tenant_id or user_id in (None, ""):
        return False
    max_age = step_up_max_age_seconds()
    if max_age <= 0:
        return False
    try:
        payload = jwt.decode(
            token.strip(),
            get_config().JWT_SECRET,
            algorithms=["HS256"],
            options={"require": ["exp", "iat", "sub", "tenant_id"]},
        )
    except jwt.PyJWTError:
        return False
    if payload.get("type") != _STEP_UP_TOKEN_TYPE:
        return False
    if str(payload.get("tenant_id") or "") != str(tenant_id):
        return False
    if str(payload.get("sub") or "") != str(user_id):
        return False
    issued_at = payload.get("iat")
    if not isinstance(issued_at, (int, float)):
        return False
    now = datetime.now(timezone.utc).timestamp()
    if issued_at > now + _CLOCK_SKEW_SECONDS:
        return False
    # 配置窗口调小后，旧凭证即使未到 exp 也立即失效。
    return (now - issued_at) <= max_age
