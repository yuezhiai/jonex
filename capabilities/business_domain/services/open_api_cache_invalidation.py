"""开放 API Key 自省缓存主动失效（business_domain → Sidecar 内部端点）。

business_domain 不直连 Sidecar 的 Redis：写授权后调用 Sidecar 内部端点清理该 Key
的自省缓存；端点失败只告警，由 Sidecar 默认 5 秒 TTL 兜底。

``SIDECAR_URL`` 未配置时跳过（单测 / 非完整部署环境不应发起外部连接）。
"""

from __future__ import annotations

import logging
import os

import httpx

from jonex_core.security.internal_auth import get_internal_auth

logger = logging.getLogger(__name__)

_INVALIDATE_PATH = "/internal/open-api-keys/invalidate"


async def invalidate_open_api_key_cache(key_hash: str | None) -> None:
    """尽力失效 Sidecar 中某 Key 的自省缓存；任何失败都不抛出。"""
    if not key_hash:
        return
    base_url = (os.getenv("SIDECAR_URL") or "").strip()
    if not base_url:
        return
    try:
        token = get_internal_auth().generate_token("business_domain")
        async with httpx.AsyncClient(timeout=1.0) as client:
            response = await client.post(
                f"{base_url.rstrip('/')}{_INVALIDATE_PATH}",
                json={"key_hash": key_hash},
                headers={"Authorization": f"Bearer {token}"},
            )
        if response.status_code >= 400:
            logger.warning(
                "Sidecar 开放 API Key 缓存失效返回异常状态（由 TTL 兜底）: status=%s",
                response.status_code,
            )
    except Exception as exc:  # noqa: BLE001 - 失效失败不阻塞管理面写入
        logger.warning(
            "Sidecar 开放 API Key 缓存失效调用失败（由 TTL 兜底）: %s", exc
        )
