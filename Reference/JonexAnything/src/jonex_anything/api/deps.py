"""认证与租户解析。

X-API-Key 认调用方（全局内部 key，不绑定租户）；X-Tenant-ID 定业务租户。

**两件事放在同一个依赖里按固定顺序做**：先校验 key（401），再解析租户（400）。
不拆成两个依赖 —— FastAPI 不保证多个依赖之间的求值顺序，拆开会让
「既无 key 又无租户」的请求返回哪个状态码变得不确定。
"""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Header

from jonex_anything.infra.settings import get_settings
from jonex_anything.kernel.errors import AuthError, TenantError

# 与平台「禁止默认租户」一致
FORBIDDEN_TENANTS = frozenset({"", "default", "default_tenant", "system"})


async def authorize(
    x_api_key: Annotated[str | None, Header(alias="X-API-Key")] = None,
    x_tenant_id: Annotated[str | None, Header(alias="X-Tenant-ID")] = None,
) -> str:
    """校验 API key，解析并返回业务租户。顺序固定：401 优先于 400。

    本函数保证 **key→401 先于 tenant→400**，但**不**保证「一切未认证请求都是 401」：
    请求体无法解析为 JSON 时，FastAPI 在求解依赖**之前**就抛出 RequestValidationError → 400。
    该边界依赖 FastAPI 的求值顺序，与认证逻辑无关。
    """
    # 用 bytes 比较：secrets.compare_digest 对含非 ASCII 的 **str** 会抛 TypeError，
    # 而 Starlette 按 latin-1 解码请求头，任意 >=0x80 的字节都会走到这里 ——
    # 那会让未认证请求拿到 500 而不是 401。
    supplied = (x_api_key or "").encode("utf-8", "surrogateescape")
    expected = get_settings().api_key
    if not expected:
        # 自防御：不得依赖 Settings 的强校验 —— 测试会 monkeypatch get_settings，
        # 一旦有人传 api_key=""，b"" == b"" 会让无 key 请求通过认证。
        raise AuthError("服务端未配置 API key，拒绝一切请求")
    if not secrets.compare_digest(supplied, expected.encode("utf-8")):
        raise AuthError("无效的 X-API-Key")

    tenant = (x_tenant_id or "").strip()
    if tenant in FORBIDDEN_TENANTS:
        raise TenantError("X-Tenant-ID 缺失或为禁用值", detail={"tenant_id": tenant})
    return tenant
