#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""服务可用性门禁与调用时间记录。

鉴权通过后仍需判定「领域服务/所属空间是否可用、是否已发布/停用」，以及
知识写入目标的空间与服务依赖。门禁查询失败按层 fail-open（软治理），
唯一 fail-closed 是查到了确定结论（服务/KB 不存在）。
"""

import asyncio
import logging
import uuid

from db import get_pool

logger = logging.getLogger("mcp.auth")


# 系统写服务固定 service_id / tool 名（与 capabilities/platform/repository
# /mcp_service_repository.py 的 SYSTEM_SERVICE_ID / SYSTEM_SERVICE_TOOL 保持一致）
SYSTEM_SERVICE_ID = "system.knowledge_document_write"
SYSTEM_SERVICE_TOOL = "knowledge_document_write"


async def touch_service_call(tenant_id: str, service_id: str) -> None:
    """更新服务目录「最近调用时间」（服务级）。

    领域服务只 UPDATE、不 INSERT：调用能走到这里说明 ``_check_service_scope``
    已放行，发布行必然存在。若此前用 UPSERT 并插入 ``is_published=0``，而该列
    现在也参与可用性判定，就会把「首次调用成功 → 插入未发布行 → 第二次被拒」
    锁死自己。

    系统写服务仍 UPSERT：它的发布行由 platform 侧懒 seed，目录页若从未打开过
    就还没有行；插入时固定 ``is_published=1`` / ``service_type='system'``。
    冲突时一律只刷新 last_call_at，不覆盖发布状态与 tool 配置。
    """
    if not service_id:
        return
    pool = await get_pool()
    async with pool.acquire() as conn:
        if service_id == SYSTEM_SERVICE_ID:
            await conn.execute(
                """
                INSERT INTO platform.mcp_service_publish
                    (id, tenant_id, service_id, is_published, service_type, tool,
                     last_call_at, created_at)
                VALUES ($1, $2, $3, 1, 'system', $4, NOW(), NOW())
                ON CONFLICT (tenant_id, service_id)
                DO UPDATE SET last_call_at = NOW()
                """,
                uuid.uuid4().hex,
                tenant_id,
                service_id,
                SYSTEM_SERVICE_TOOL,
            )
            return
        result = await conn.execute(
            """
            UPDATE platform.mcp_service_publish
               SET last_call_at = NOW()
             WHERE tenant_id = $1
               AND service_id = $2
            """,
            tenant_id,
            service_id,
        )
        # 影响 0 行说明「服务被成功调用却没有发布记录」——数据面异常（发布行
        # 丢失、迁移遗漏、绕过发布直连调用）。打点不补假数据，只把它暴露出来。
        if result == "UPDATE 0":
            logger.warning(
                "Touch skipped: no publish row for service_id=%s tenant=%s",
                service_id,
                tenant_id,
            )


# 服务不可调用原因（``service_block_reason`` 的返回值；None 表示可调用）
SERVICE_BLOCK_STOPPED = "stopped"
SERVICE_BLOCK_UNPUBLISHED = "unpublished"
# 领域服务自身停用（``knowledge_base.services`` 的 status/enabled）
SERVICE_BLOCK_DISABLED = "disabled"
# 领域服务所属空间停用/删除（``knowledge_base.spaces`` 的 status）
SERVICE_BLOCK_SPACE_DISABLED = "space_disabled"

# 写入目标不可用原因（``write_target_block_reason`` 的返回值；None 表示可写）
WRITE_BLOCK_KB_NOT_FOUND = "kb_not_found"
WRITE_BLOCK_SPACE_DISABLED = "space_disabled"
WRITE_BLOCK_SERVICE_DISABLED = "service_disabled"


def _service_row_disabled(row) -> bool:
    """``knowledge_base.services`` 行是否处于停用态。

    停用口径：``status != 'active'`` 或 ``COALESCE(enabled, 1) = 0``。
    ``enabled`` 可空，NULL 按默认启用处理（``enabled is not None and == 0``
    才算停用）；``status`` 为 NULL 不等于 ``'active'``，按异常数据判停用。
    """
    if row["status"] != "active":
        return True
    enabled = row["enabled"]
    return enabled is not None and enabled == 0


async def service_block_reason(tenant_id: str, service_id: str) -> str | None:
    """返回单个服务不可调用的原因；可调用时返回 ``None``。

    单条判定是批量实现的单元素包装，谓词、判定顺序与失败口径只在
    :func:`block_reasons_for_services` 维护一份，避免两套实现漂移。
    空值与系统写服务不查库，直接放行。
    """
    if not service_id or service_id == SYSTEM_SERVICE_ID:
        return None
    return (await block_reasons_for_services(tenant_id, [service_id])).get(service_id)


# 写入目标依赖项查询：一条 SQL 同时取 KB 所属空间状态、是否绑定服务、是否有启用服务。
# 谓词必须与能力层 ``service_availability.require_kb_has_enabled_service`` 同口径：
# - 空间：``status = 'active'`` + 租户 + 未软删；
# - 服务：``status = 'active' AND COALESCE(enabled, 1) <> 0``；
# - ``s.space_id = ki.space_id``：禁止用其他空间的启用服务给该 KB「背书」。
# 改谓词必须两处同步（与 ``_SERVICE_SEARCHABLE_WHERE`` 的同步纪律一致）。
_WRITE_TARGET_SQL = """
SELECT ki.space_id,
       sp.status AS space_status,
       EXISTS (
           SELECT 1
             FROM knowledge_base.service_knowledge_bases skb
            WHERE skb.tenant_id = ki.tenant_id
              AND skb.kb_id = ki.id
              AND skb.is_deleted = 0
       ) AS has_any_service,
       EXISTS (
           SELECT 1
             FROM knowledge_base.service_knowledge_bases skb
             JOIN knowledge_base.services s
               ON s.id = skb.service_id
              AND s.tenant_id = skb.tenant_id
              AND s.is_deleted = 0
            WHERE skb.tenant_id = ki.tenant_id
              AND skb.kb_id = ki.id
              AND skb.is_deleted = 0
              AND s.space_id = ki.space_id
              AND s.status = 'active'
              AND COALESCE(s.enabled, 1) <> 0
       ) AS has_enabled_service
  FROM knowledge_base.knowledge_info ki
  LEFT JOIN knowledge_base.spaces sp
    ON sp.id = ki.space_id
   AND sp.tenant_id = ki.tenant_id
   AND sp.is_deleted = 0
 WHERE ki.tenant_id = $1
   AND ki.id = $2
   AND ki.is_deleted = 0
 LIMIT 1
"""


async def write_target_block_reason(tenant_id: str, kb_id: str) -> str | None:
    """返回 MCP 知识写入目标不可用的原因；可写时返回 ``None``。

    写授权（``write_grants``）在创建时只校验 KB 归属与目录归属，授权后领域服务
    或空间被停用不会自动解除授权。本函数在使用时复核：

    1. KB 不存在 / 跨租户 / 硬删 / 软删 → ``"kb_not_found"``；
    2. KB 所属空间不存在 / 软删 / ``status != 'active'`` → ``"space_disabled"``；
    3. KB 绑定了领域服务，但没有任何启用中的服务 → ``"service_disabled"``。
       「启用」取「或」口径：``status='active'`` 且 ``COALESCE(enabled, 1) <> 0``；
    4. KB 未绑定任何领域服务 → 视为不依赖服务，只判空间（返回 ``None``）。

    失败口径与 ``service_block_reason`` 一致（软治理，fail-open）：连接池未初始化、
    表缺失或瞬时抖动只记 warning 并放行。鉴权本身已依赖同一数据库，DB 不可用时
    请求走不到这里；若在此 fail-closed，一次抖动会让全部写入不可用。唯一的
    fail-closed 是「查到了确定结论」——KB 不存在、空间停用、服务全停。

    返回的字符串会原样进入 MCP ``structuredContent.data.reason``，文案由
    ``tools._write_block_message`` 统一映射。
    """
    try:
        pool = await get_pool()
    except Exception:
        logger.warning(
            "Failed to check write target for kb_id=%s, allow by default",
            kb_id,
            exc_info=True,
        )
        return None

    try:
        async with pool.acquire() as conn:
            row = await conn.fetchrow(_WRITE_TARGET_SQL, tenant_id, kb_id)
    except Exception:
        logger.warning(
            "Failed to check write target for kb_id=%s, allow by default",
            kb_id,
            exc_info=True,
        )
        return None

    if row is None:
        return WRITE_BLOCK_KB_NOT_FOUND
    if row["space_status"] != "active":
        return WRITE_BLOCK_SPACE_DISABLED
    if row["has_any_service"] and not row["has_enabled_service"]:
        return WRITE_BLOCK_SERVICE_DISABLED
    return None


async def block_reasons_for_services(
    tenant_id: str, service_ids: list[str]
) -> dict[str, str]:
    """服务可用性门禁（单条与批量共用实现）。

    返回 ``{service_id: "disabled" | "space_disabled" | "stopped" | "unpublished"}``，
    **只含不可用服务**；可用服务、无发布行、系统写服务都不出现在结果里。投放
    目录时据此隐藏，避免「列得出来但调不通」——领域服务停用/禁用、所属空间停用、
    运营停用与取消发布都隐藏。单条调用方 ``service_block_reason`` 是本函数的
    单元素包装，谓词与失败口径只在这里维护。

    判定顺序，**先查领域服务及其所属空间、再查 MCP 发布表**，前层结论优先：

    ① ``knowledge_base.services``（领域服务是否还活着）
      - 查不到行（服务被删/租户不符/软删）→ ``"disabled"``。服务被删不该
        退化成「无主可查」：授权表里残留的映射不能让已删除服务继续响应。
      - ``status != 'active'`` 或 ``COALESCE(enabled, 1) = 0`` → ``"disabled"``。
        领域服务停用/禁用不会联动发布表（实测：``status=inactive``
        后发布行 ``stopped_at`` 仍为空，已授权 Key 仍能检索），所以必须在这里
        独立判定。
      - 服务所属空间（``LEFT JOIN knowledge_base.spaces``）查不到行、已软删或
        ``status != 'active'`` → ``"space_disabled"``。MCP 只传 ``service_id``、
        不传 ``domain_space_id``，能力层的空间闸门吃不到；这里按服务反查空间，
        与 Web 检索「禁用空间不可用」同口径。

    ② ``platform.mcp_service_publish``（可调用条件与平台侧
      ``_derive_publish_status`` 的 published 一致：``is_published=1`` 且
      ``stopped_at`` 为空）
      - ``stopped_at`` 非空 → ``"stopped"``（运营点「停用」）；
      - 有发布行且 ``is_published=0`` → ``"unpublished"``（运营点「取消发布」，
        该动作会把服务从 MCP 目录下架，已授权 Key 也必须同步失效）；
      - 无发布行 → 放行。从未发布过的服务不会有 Key 授权（授权时校验已发布），
        无记录更可能是目录页从未打开、stub 未补，属数据面问题；此处放行避免
        异常数据把全部工具打成不可用。

    放行范围：系统写服务 → 不查库、不出现在结果里（语义上恒为 published）。

    失败口径（软治理，不 fail-closed）：连接池或某层查询异常（表缺失、瞬时
    抖动）→ 记 warning 并**跳过该层**，已确定的另一层结论保留；两层都异常时
    返回空 dict（全部可用）。鉴权本身已依赖同一数据库，DB 不可用时请求根本
    走不到这里；若在此 fail-closed，一次抖动会让全部工具不可用。唯一的
    fail-closed 是「``services`` 表能查通但查不到该服务行」——那是确定性结论
    （服务不存在），不是查询失败。
    """
    ids = [sid for sid in service_ids if sid and sid != SYSTEM_SERVICE_ID]
    if not ids:
        return {}
    try:
        pool = await get_pool()
    except Exception:
        logger.warning(
            "Failed to batch check availability for tenant=%s, allow by default",
            tenant_id,
            exc_info=True,
        )
        return {}

    blocked: dict[str, str] = {}

    # ① 领域服务自身状态 + 所属空间状态。查询异常 → 跳过本层。
    try:
        async with pool.acquire() as conn:
            service_rows = await conn.fetch(
                """
                SELECT s.id, s.status, s.enabled, sp.status AS space_status
                  FROM knowledge_base.services s
                  LEFT JOIN knowledge_base.spaces sp
                    ON sp.id = s.space_id
                   AND sp.tenant_id = s.tenant_id
                   AND sp.is_deleted = 0
                 WHERE s.tenant_id = $1
                   AND s.id = ANY($2::text[])
                   AND s.is_deleted = 0
                """,
                tenant_id,
                ids,
            )
    except Exception:
        logger.warning(
            "Failed to batch check domain service status for tenant=%s, "
            "fall back to publish table",
            tenant_id,
            exc_info=True,
        )
    else:
        found = {row["id"]: row for row in service_rows}
        for sid in ids:
            row = found.get(sid)
            if row is None or _service_row_disabled(row):
                blocked[sid] = SERVICE_BLOCK_DISABLED
            elif row["space_status"] != "active":
                blocked[sid] = SERVICE_BLOCK_SPACE_DISABLED

    # ② MCP 发布表。查询异常 → 跳过本层（已确定的服务停用结论仍保留）。
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT service_id, is_published, stopped_at
                  FROM platform.mcp_service_publish
                 WHERE tenant_id = $1
                   AND service_id = ANY($2::text[])
                """,
                tenant_id,
                ids,
            )
    except Exception:
        logger.warning(
            "Failed to batch check publish status for tenant=%s, "
            "keep domain-service verdicts only",
            tenant_id,
            exc_info=True,
        )
        return blocked
    for row in rows:
        if row["stopped_at"] is not None:
            blocked.setdefault(row["service_id"], SERVICE_BLOCK_STOPPED)
        elif not row["is_published"]:
            blocked.setdefault(row["service_id"], SERVICE_BLOCK_UNPUBLISHED)
    return blocked


def touch_service_call_async(tenant_id: str, service_id: str | None) -> None:
    """不阻塞工具主路径地记录服务调用时间（无 service_id 时静默跳过）。"""
    if not service_id:
        return
    asyncio.create_task(_touch_service_call_fire(tenant_id, service_id))


async def _touch_service_call_fire(tenant_id: str, service_id: str) -> None:
    """Fire-and-forget 写 last_call_at；失败静默，不影响工具调用结果。"""
    try:
        await touch_service_call(tenant_id, service_id)
    except Exception:
        logging.getLogger("mcp.auth").debug(
            "Failed to touch last_call_at for service_id=%s", service_id, exc_info=True
        )
