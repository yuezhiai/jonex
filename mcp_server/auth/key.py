#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""MCP Key 查询与最近使用时间写入（函数式 Repository）。

鉴权主路径按 key_hash 查表（双盐候选合并为一次 ANY 查询），服务级权限一次
预载；last_used 写入走 fire-and-forget，失败不阻塞鉴权主路径。
"""

import logging

from db import get_pool


async def find_by_key_hashes(key_hashes: list[str]) -> dict | None:
    """按一组候选哈希查找有效的统一 MCP Key 记录（双盐一次查询）。

    「Key 有效」现在包含两层含义，均由 SQL 隐式判定：
      1. Key 自身 active：未撤销/未停用/未过期/未删除
         （revoked_at / disabled_at / expires_at / is_deleted）；
      2. Key 所属租户 active：``platform.tenants`` 满足 ``is_deleted = 0 AND status = 1``。
         与平台登录链路（TenantRepository.list_active_by_ids）口径一致——租户被软删
         或停用后，其存量 Key 不能再访问残留 KB 数据。

    租户状态不做额外区分：任何一条不满足都返回 None，由调用方统一抛 401
    「认证失败」，不泄露租户是删除了还是停用了。

    使用参数化查询 $1；allowed_kb_ids / write_grants 为 JSONB，asyncpg 自动
    反序列化为 list。

    调用方传入 ``crypto.candidate_hashes()`` 的结果，一次查询即可放行盐轮换
    之前签发的存量 Key（legacy 兜底）；只查当前盐会让存量 Key 全部 401。
    ``array_position`` 保证候选列表靠前的哈希优先命中（当前盐在前），与原逐个
    查询的语义一致。空列表直接返回 None，不打开连接。

    Args:
        key_hashes: 候选 HMAC-SHA256 hash（64 字符 hex），当前盐在前

    Returns:
        dict: {'id', 'tenant_id', 'allowed_kb_ids', 'space_id', 'write_grants'} 或 None
    """
    if not key_hashes:
        return None

    pool = await get_pool()
    async with pool.acquire() as conn:
        row = await conn.fetchrow(
            """SELECT k.id, k.tenant_id, k.allowed_kb_ids, k.space_id, k.write_grants
               FROM platform.mcp_keys k
               JOIN platform.tenants t
                 ON t.id = k.tenant_id
                AND t.is_deleted = 0
                AND t.status = 1
               WHERE k.key_hash = ANY($1::text[])
                 AND k.revoked_at IS NULL
                 AND k.disabled_at IS NULL
                 AND k.is_deleted = 0
                 AND (k.expires_at IS NULL OR k.expires_at > NOW())
               ORDER BY array_position($1::text[], k.key_hash)
               LIMIT 1""",
            key_hashes,
        )
    if row is None:
        return None
    return dict(row)


async def find_service_permissions(key_id: str) -> dict[str, str]:
    """预载 Key 的服务级权限映射（service_id → permission_level）。

    统一 Key 体系下服务级权限唯一真源是 mcp_key_service_mappings 中间表。
    鉴权中间件一次查出全部映射，供守卫函数按 service_id 判定 call/view。

    Args:
        key_id: MCP Key 的 ID

    Returns:
        dict[str, str]: {service_id: permission_level}，无映射返回空 dict
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            """SELECT service_id, permission_level
               FROM platform.mcp_key_service_mappings
               WHERE mcp_key_id = $1""",
            key_id,
        )
    return {row["service_id"]: row["permission_level"] for row in rows}


async def update_last_used(key_id: str, ip: str) -> None:
    """更新 MCP Key 最近使用时间和 IP（fire-and-forget）。

    使用 PostgreSQL NOW() 函数和参数化查询 $1/$2。

    Args:
        key_id: MCP Key 的 ID
        ip: 客户端 IP 地址（来自 scope['client'][0]）
    """
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE platform.mcp_keys SET last_used_at = NOW(), last_used_ip = $1 WHERE id = $2",
            ip,
            key_id,
        )


async def _update_last_used_fire(key_id: str, ip: str) -> None:
    """Fire-and-forget 更新 last_used。

    统一 Key 全部落在 mcp_keys（含 last_used_at/last_used_ip 列），无需按来源表分流。
    写 DB 失败静默丢弃，不阻塞鉴权主路径。
    """
    try:
        await update_last_used(key_id, ip)
    except Exception:
        logging.getLogger("mcp.auth").debug(
            "Failed to update last_used for key_id=%s", key_id, exc_info=True
        )
