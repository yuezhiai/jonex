"""开放 API 服务目录数据访问 —— 跨 schema 只读查询层。

本仓储只服务开放 API 目录（资源授权页），不复用 MCP 服务目录仓储：

- 只读 ``knowledge_base.spaces`` / ``knowledge_base.services`` /
  ``knowledge_base.service_knowledge_bases`` / ``knowledge_base.knowledge_info``；
- 不依赖 ``platform.mcp_service_publish``（开放 API 不关心 MCP 发布态）；
- platform 容器不含 knowledge_base 代码，跨 schema 查询只能使用
  ``sqlalchemy.text()`` 原始 SQL，禁止 import knowledge_base 模块。
"""
from __future__ import annotations

from typing import Optional

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_core.common.tenant import require_tenant

#: 空间列表 SQL（全部静态字面量，禁止按请求拼接条件片段）。
#: 普通用户与租户管理员走两条完整常量；可变的 ``space_ids`` 只进绑定参数。
_LIST_SPACES_SQL = """
    SELECT id, name FROM knowledge_base.spaces
    WHERE tenant_id = :tenant_id AND is_deleted = 0 AND status = 'active'
    ORDER BY created_at ASC NULLS LAST, id ASC
"""

_LIST_SPACES_FILTERED_SQL = """
    SELECT id, name FROM knowledge_base.spaces
    WHERE tenant_id = :tenant_id AND is_deleted = 0 AND status = 'active'
      AND id = ANY(:space_ids)
    ORDER BY created_at ASC NULLS LAST, id ASC
"""

_CATALOG_SERVICE_SQL = """
    SELECT
        s.id,
        s.name,
        s.space_id,
        COALESCE(sp.name, '') AS space_name,
        s.enabled,
        COALESCE(s.status, 'active') AS service_status,
        COALESCE(
            (
                SELECT jsonb_agg(
                    jsonb_build_object('id', d.kb_id, 'name', d.name)
                    ORDER BY d.kb_id
                )
                FROM (
                    SELECT DISTINCT skb.kb_id, ki.name
                    FROM knowledge_base.service_knowledge_bases skb
                    JOIN knowledge_base.knowledge_info ki
                        ON ki.id = skb.kb_id
                       AND ki.tenant_id = skb.tenant_id
                       AND ki.is_deleted = 0
                    WHERE skb.service_id = s.id
                      AND skb.tenant_id = :tenant_id
                      AND skb.is_deleted = 0
                ) d
            ),
            '[]'::jsonb
        ) AS kbs
    FROM knowledge_base.services s
    LEFT JOIN knowledge_base.spaces sp
        ON sp.id = s.space_id
       AND sp.tenant_id = :tenant_id
       AND sp.is_deleted = 0
    WHERE s.tenant_id = :tenant_id
      AND s.space_id = :space_id
      AND s.is_deleted = 0
    ORDER BY s.created_at DESC
"""


class OpenApiCatalogRepository:
    """开放 API 目录跨 schema 只读仓储。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_spaces(
        self,
        tenant_id: str,
        *,
        space_ids: Optional[set[str]] = None,
    ) -> list[dict]:
        """返回调用者可授权的活跃且未删除领域空间。

        ``space_ids`` 为 ``None`` 表示租户管理员（全部活跃空间）；传入集合
        时按集合过滤（普通用户只返回其 ``space_manager`` 空间），空集合直接
        返回 ``[]``，不拼 ``ANY()``。
        """
        tenant_id = require_tenant(tenant_id)
        if space_ids is not None and not space_ids:
            return []

        params: dict = {"tenant_id": tenant_id}
        if space_ids is not None:
            sql = _LIST_SPACES_FILTERED_SQL
            params["space_ids"] = sorted(space_ids)
        else:
            sql = _LIST_SPACES_SQL

        result = await self.session.execute(sa_text(sql), params)
        return [{"id": row[0], "name": row[1]} for row in result.all()]

    async def list_services(self, tenant_id: str, *, space_id: str) -> list[dict]:
        """返回指定空间下未删除的领域服务及成对知识库。

        只读 ``knowledge_base`` 表，不关联 MCP 发布表；知识库由
        ``service_knowledge_bases`` 与 ``knowledge_info`` 去重成对聚合，
        名称含逗号也不会被拆开。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            sa_text(_CATALOG_SERVICE_SQL),
            {"tenant_id": tenant_id, "space_id": space_id},
        )

        output: list[dict] = []
        for row in result.all():
            row_dict = dict(row._mapping)
            raw_kbs = row_dict.pop("kbs", None) or []
            row_dict["kbs"] = [
                {"id": item.get("id") or "", "name": item.get("name") or ""}
                for item in raw_kbs
                if isinstance(item, dict) and item.get("id")
            ]
            output.append(row_dict)
        return output
