"""领域服务可用性判定 — 知识检索的「服务 / 空间」闸门。

职责边界：只做判定（查询 + 抛异常），不修改任何数据。

背景：
知识检索必须按「领域服务可用性」判定，不能只看空间角色 / KB 授权 ——

- 服务必须存在、属于当前租户、未软删、``status='active'`` 且
  ``COALESCE(enabled,1) <> 0``；否则拒绝（``3028``）。
- 服务所属空间必须可用（``spaces.status='active'`` 且未软删）；否则拒绝。
  MCP / API Key 链路只传 ``service_id``，空间判定必须由 ``get_service_space_id``
  反查后交给 ``require_space_active``，不能只依赖报文体里的 ``domain_space_id``。
- 空间下必须至少有 1 个启用中的服务；否则该空间不可检索（``3029``）。
- 停用口径取「或」：``status != 'active'`` **或** ``enabled == 0``。
  页面停用按钮写 ``status``、``/disable`` 端点写 ``enabled``，两条写入口都要覆盖。

为什么单列模块而不是塞进 ``space_permission_service``：空间角色是**授权**维度，
服务可用性是**资源可用性**维度 —— 管理员同样受限，且判定谓词完全不同（后者带
``status`` / ``enabled``）。两个维度不要合并，合并即回归。

``enabled`` 是 ``SmallInteger`` 且可为 NULL：谓词必须写 ``COALESCE(enabled,1) <> 0``，
不能写 ``enabled = 1``（NULL 会被误判为不可用）。
"""
from __future__ import annotations

from sqlalchemy import text

from jonex_core.common import get_db_session
from jonex_core.common.exceptions import (
    ServiceNotSearchableError,
    SpaceNoEnabledServiceError,
)
from jonex_core.common.service_availability import (
    SERVICE_SEARCHABLE_WHERE as _SERVICE_SEARCHABLE_WHERE,
    searchable_service_conditions,
)
from jonex_core.common.tenant import require_tenant

# 谓词唯一定义点已上移内核（``jonex_core.common.service_availability``）：
# platform 容器不带 KB 依赖链，无法直接引用本模块，只能两边各自复制。
# 这里保留私有别名与再导出，既有 import 点无需改动。


async def require_service_searchable(tenant_id: str, service_id: str) -> None:
    """服务不存在 / 跨租户 / 已软删 / 停用（status 或 enabled 任一不满足）→ ``3028``。

    只判可用性，不解析服务关联的 KB —— ``_resolve_service_id_to_kb_ids`` 见到
    ``knowledge_base_ids`` 就短路，服务状态在那里永远查不到，所以必须由本函数
    独立兜住（服务解析函数见到 ``knowledge_base_ids`` 会提前返回，那里永远查不到
    服务状态）。
    """
    tenant_id = require_tenant(tenant_id)
    if not service_id:
        raise ServiceNotSearchableError(details={"service_id": ""})

    async with get_db_session() as session:
        row = (await session.execute(
            text(
                "SELECT id FROM knowledge_base.services "
                f"WHERE id=:sid AND {_SERVICE_SEARCHABLE_WHERE}"
            ),
            {"sid": service_id, "t": tenant_id},
        )).first()

    if row is None:
        raise ServiceNotSearchableError(details={"service_id": service_id})


async def get_service_space_id(tenant_id: str, service_id: str) -> str | None:
    """服务所属空间 id（同租户、未软删）；服务不存在 / 跨租户 / 已软删 → ``None``。

    供**只拿到 ``service_id``、拿不到 ``domain_space_id``** 的检索链路（MCP 工具、
    API Key 直连、内部调用）反查空间：这些链路不经过 ``_filter_search_kbs``，
    空间停用无法从 KB 维度兜住，必须按服务反查后用 ``require_space_active``
    判定。服务行缺失属于确定性结论，由调用方的 ``require_service_searchable``
    先报 ``3028``，本函数不重复报错。
    """
    tenant_id = require_tenant(tenant_id)
    if not service_id:
        return None

    async with get_db_session() as session:
        row = (await session.execute(
            text(
                "SELECT space_id FROM knowledge_base.services "
                "WHERE id=:sid AND tenant_id=:t AND is_deleted=0 "
                "LIMIT 1"
            ),
            {"sid": service_id, "t": tenant_id},
        )).first()

    return (row[0] or None) if row else None


async def get_space_ids_with_enabled_service(
    tenant_id: str, space_ids: list[str] | None = None
) -> set[str]:
    """返回「至少有 1 个启用中服务」的空间 id 集合。

    ``space_ids`` 为 ``None`` 时查全租户；空列表直接返回空集合（不发 SQL）。
    一次 SQL 批量判定，供多 KB 检索剔除无启用服务空间下的 KB（零 N+1）。
    """
    tenant_id = require_tenant(tenant_id)

    params: dict = {"t": tenant_id}
    sql = (
        "SELECT DISTINCT space_id FROM knowledge_base.services "
        f"WHERE {_SERVICE_SEARCHABLE_WHERE}"
    )
    if space_ids is not None:
        normalized = [s for s in space_ids if s]
        if not normalized:
            return set()
        sql += " AND space_id = ANY(:space_ids)"
        params["space_ids"] = normalized

    async with get_db_session() as session:
        rows = (await session.execute(text(sql), params)).all()
    return {row[0] for row in rows if row[0]}


async def require_space_has_enabled_service(tenant_id: str, space_id: str) -> None:
    """空间下没有任何启用中的服务 → ``3029``。

    与空间「禁用」是两件事：空间本身可以是 active 的，只是其下服务全部停用 /
    尚未创建，此时检索入口不可用。
    """
    if not space_id:
        raise SpaceNoEnabledServiceError(details={"space_id": ""})

    enabled_space_ids = await get_space_ids_with_enabled_service(
        tenant_id, [space_id]
    )
    if space_id not in enabled_space_ids:
        raise SpaceNoEnabledServiceError(details={"space_id": space_id})


async def require_kb_has_enabled_service(
    tenant_id: str, kb_id: str, space_id: str | None = None
) -> None:
    """知识库绑定的领域服务必须至少有一个启用中；未绑定任何服务时放行。

    写入侧专用。检索侧的「空间至少一个启用服务」（``require_space_has_enabled_service``）
    回答的是「这个空间还能不能检索」，本函数回答的是「这个 KB 还有没有启用的
    写入消费方」——两者维度不同，不要互相替代。

    判定口径：

    - ``bound_count == 0``（KB 未绑定任何领域服务）→ 放行。KB 可以独立于领域
      服务存在，此时只由空间可用性约束；
    - ``bound_count > 0`` 且 ``enabled_count == 0`` → 拒绝（``3029``）；
    - 启用谓词与 ``_SERVICE_SEARCHABLE_WHERE`` 完全一致：``status='active'`` 且
      ``COALESCE(enabled, 1) <> 0``；
    - 传 ``space_id`` 时要求服务与 KB 同空间（``s.space_id = :space_id``），
      防止用其他空间的启用服务给该 KB「背书」。

    ``bound_count`` 只数未软删的绑定行（不 JOIN 服务），``enabled_count`` 才
    JOIN 服务并过滤状态；这样「绑定行还在、服务已软删/停用」仍判不可用，不会被
    误当成「从未绑定」而放行。
    """
    tenant_id = require_tenant(tenant_id)
    if not kb_id:
        raise SpaceNoEnabledServiceError(details={"kb_id": ""})

    params: dict = {"t": tenant_id, "kb": kb_id}
    space_clause = ""
    if space_id:
        space_clause = "AND s.space_id = :space_id"
        params["space_id"] = space_id

    sql = f"""
        SELECT
            (SELECT COUNT(*)
               FROM knowledge_base.service_knowledge_bases skb
              WHERE skb.tenant_id = :t
                AND skb.kb_id = :kb
                AND skb.is_deleted = 0) AS bound_count,
            (SELECT COUNT(*)
               FROM knowledge_base.service_knowledge_bases skb
               JOIN knowledge_base.services s
                 ON s.id = skb.service_id
                AND s.tenant_id = skb.tenant_id
                AND s.is_deleted = 0
              WHERE skb.tenant_id = :t
                AND skb.kb_id = :kb
                AND skb.is_deleted = 0
                {space_clause}
                AND s.status = 'active'
                AND COALESCE(s.enabled, 1) <> 0) AS enabled_count
    """

    async with get_db_session() as session:
        row = (await session.execute(text(sql), params)).first()

    if row is None or int(row[0] or 0) == 0:
        return
    if int(row[1] or 0) == 0:
        raise SpaceNoEnabledServiceError(
            message="知识库关联的领域服务已停用，无法写入",
            details={"kb_id": kb_id},
        )
