"""开放 API Key 自省 —— 外部认证链的唯一事实来源。

Sidecar 收到 ``Authorization: Bearer yxa_...`` 后没有数据库连接，必须由 platform
以内部调用换取身份。本模块只负责判定链的**前 5 步**，顺序固定、逐步短路：

1. 请求未携带 ``key_hash``                       → ``KEY_MISSING``
2. 哈希格式非法 / 库中不存在（含软删）            → ``KEY_INVALID``
3. ``revoked_at`` 非空                           → ``KEY_REVOKED``
4. ``expires_at`` 已过                           → ``KEY_EXPIRED``
5. ``disabled_at`` 非空                          → ``KEY_DISABLED``
判定全部通过时 ``status="active"``。

第 6–10 步（租户 active、服务授权、操作级、资源级、空间一致性）属于开放运行时
的资源链路，不在本模块 —— 自省只能回答「这个 Key 现在是否可用、它被授了什么」。

约束：
* **只按 ``key_hash`` 唯一索引单点查询**，不做任何前缀 / 模糊 / 全表匹配；
* 返回值只含判定所需摘要，**不返回哈希、不返回明文、不返回授权明细全文**；
* 不做缓存 —— 30s Redis 缓存、负结果短 TTL、自省失败 fail-closed 都在 Sidecar 侧。

"""

from __future__ import annotations

import re
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.models.open_api_key import OpenApiKey
from capabilities.platform.repository.open_api_key_repository import (
    OpenApiKbGrantRepository,
    OpenApiKeyRepository,
    OpenApiServiceGrantRepository,
)

#: 判定结果码（Sidecar 按这些值映射外部错误码，不要改名）
KEY_MISSING = "KEY_MISSING"
KEY_INVALID = "KEY_INVALID"
KEY_REVOKED = "KEY_REVOKED"
KEY_EXPIRED = "KEY_EXPIRED"
KEY_DISABLED = "KEY_DISABLED"
STATUS_ACTIVE = "active"

#: ``hash_mcp_key()`` 产出的小写十六进制 HMAC-SHA256（64 字符）
_KEY_HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")

_STATUS_TO_REASON = {
    "revoked": KEY_REVOKED,
    "expired": KEY_EXPIRED,
    "disabled": KEY_DISABLED,
}


def _denied(status: str) -> dict:
    """判定失败的统一形状：不泄露任何 Key 信息。"""
    return {"key_id": None, "tenant_id": None, "status": status, "grants": None}


def _build_grants(
    services: list[tuple[str, str]], kb_grants: list[tuple[str, str, int]]
) -> dict:
    """授权摘要：服务档位 + 按服务分组的「知识库 → 是否可写」。

    按服务分组而不是压平成 ``{kb: can_write}``：同一个 KB 可以在多个服务下
    出现且可写性不同，压平会让第 8 步资源级判定拿错档位。
    """
    knowledge_bases: dict[str, dict[str, dict]] = {}
    for service_id, kb_id, can_write in kb_grants:
        knowledge_bases.setdefault(service_id, {})[kb_id] = {
            "can_write": bool(can_write)
        }
    return {
        "services": {service_id: level for service_id, level in services},
        "knowledge_bases": knowledge_bases,
    }


async def introspect_api_key(session: AsyncSession, key_hash: Optional[str]) -> dict:
    """按哈希自省开放 API Key；任意一步不通过即短路返回判定结果。

    输入为空 / 格式非法属于调用方错误，同样以结构化结果返回而不是抛异常：
    Sidecar 需要把 5 种原因统一映射成对外错误码，异常会把「已撤销」和
    「服务内部故障」混成同一条 500。
    """
    if not key_hash or not key_hash.strip():
        return _denied(KEY_MISSING)

    normalized = key_hash.strip().lower()
    if not _KEY_HASH_PATTERN.match(normalized):
        return _denied(KEY_INVALID)

    key = await OpenApiKeyRepository(session).get_by_key_hash(normalized)
    if key is None or key.is_deleted:
        return _denied(KEY_INVALID)

    status = OpenApiKey._derive_status(key)
    if status != STATUS_ACTIVE:
        return _denied(_STATUS_TO_REASON.get(status, KEY_INVALID))

    services = await OpenApiServiceGrantRepository(session).get_grants(key.id)
    kb_grants = await OpenApiKbGrantRepository(session).get_grants(key.id)
    return {
        "key_id": key.id,
        "tenant_id": key.tenant_id,
        "status": STATUS_ACTIVE,
        "grants": _build_grants(services, kb_grants),
    }


__all__ = [
    "KEY_DISABLED",
    "KEY_EXPIRED",
    "KEY_INVALID",
    "KEY_MISSING",
    "KEY_REVOKED",
    "STATUS_ACTIVE",
    "introspect_api_key",
]
