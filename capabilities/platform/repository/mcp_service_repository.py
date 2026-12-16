"""
MCP 服务目录 Repository —— 跨 schema 查询聚合层。

本 Repository 跨越 platform 和 knowledge_base 两个 schema：
- platform.mcp_service_publish（ORM — 本 capability 内）
- knowledge_base.services / knowledge_base.service_knowledge_bases /
  knowledge_base.knowledge_info / knowledge_base.spaces（sa.text 原始 SQL）

⚠️ Docker 隔离：platform 容器不含 capabilities/knowledge_base/ 代码，
因此禁止 import knowledge_base ORM 模型。跨 schema 只读查询必须使用
sqlalchemy.text() 原始 SQL。
"""

import uuid as _uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func, select, text as sa_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from capabilities.platform.models.mcp_key import McpKey, McpKeyServiceMapping
from capabilities.platform.models.mcp_service import McpServicePublish
from jonex_core.common.tenant import require_tenant


# 系统内置写服务条目（WRITE-03 / DIR-02 / K7-B3）——系统服务条目的唯一事实源，
# service 层 import 这些常量构造目录条目与不可编辑守卫。
SYSTEM_SERVICE_ID = "system.knowledge_document_write"
SYSTEM_SERVICE_TOOL = "knowledge_document_write"
SYSTEM_SERVICE_NAME = "知识写入"
SYSTEM_SERVICE_DESCRIPTION = "向授权知识库写入文档"


# 跨 schema 基础查询 SQL —— 列表与详情共用。
# ⚠️ platform 容器不含 knowledge_base 代码，跨 schema 只读必须使用 sa.text() 原始 SQL。
_SERVICE_BASE_SQL = """
    SELECT
        s.id,
        s.name,
        s.description,
        s.domain_type,
        s.space_id,
        s.enabled,
        s.status AS service_status,
        s.created_at,
        s.updated_at,
        COALESCE(kb_counts.cnt, 0) AS kb_count,
        COALESCE(kb_counts.kbs, '[]'::jsonb) AS kbs,
        COALESCE(p.is_published, 0) AS is_published,
        p.published_at,
        p.published_by,
        p.stopped_at,
        p.stopped_by,
        p.tool,
        p.tool_description,
        p.service_type,
        p.last_call_at,
        sp.name AS space_name
    FROM knowledge_base.services s
    LEFT JOIN LATERAL (
        -- 成对聚合：id 与 name 来自同一个 jsonb 对象，天然同序同长。
        -- 先去重 service_knowledge_bases，避免重复关联把 kb_count 与 kbs 撑大。
        SELECT
            COUNT(*)::int AS cnt,
            COALESCE(
                jsonb_agg(
                    jsonb_build_object('id', d.kb_id, 'name', ki.name)
                    ORDER BY d.kb_id
                ),
                '[]'::jsonb
            ) AS kbs
        FROM (
            SELECT DISTINCT skb.kb_id
            FROM knowledge_base.service_knowledge_bases skb
            WHERE skb.service_id = s.id
              AND skb.tenant_id = :tenant_id
              AND skb.is_deleted = 0
        ) d
        JOIN knowledge_base.knowledge_info ki
            ON d.kb_id = ki.id AND ki.is_deleted = 0
    ) kb_counts ON true
    LEFT JOIN platform.mcp_service_publish p
        ON s.id = p.service_id AND p.tenant_id = :tenant_id
    LEFT JOIN knowledge_base.spaces sp
        ON s.space_id = sp.id AND sp.tenant_id = :tenant_id AND sp.is_deleted = 0
    WHERE s.tenant_id = :tenant_id
      AND s.is_deleted = 0
"""


class McpServiceRepository:
    """MCP 服务目录数据访问 —— 不继承 BaseRepository（跨 schema 查询不适合通用基类）。"""

    def __init__(self, session: AsyncSession):
        self.session = session

    # ------------------------------------------------------------------
    # 对外公共方法
    # ------------------------------------------------------------------

    async def list_services(
        self,
        tenant_id: str,
        search: Optional[str] = None,
        space_id: Optional[str] = None,
        source: Optional[str] = None,
        status_filter: Optional[str] = None,
    ) -> list[dict]:
        """跨 schema 聚合查询 domain services。

        从 knowledge_base.services 读取服务列表，LEFT JOIN：
        - LATERAL 子查询聚合 KB 计数与名称（knowledge_base.service_knowledge_bases + knowledge_base.knowledge_info）
        - platform.mcp_service_publish 获取发布状态
        - knowledge_base.spaces 获取空间名称

        筛选参数：
        - search：服务名或 MCP Tool 名模糊匹配（s.name / p.tool ILIKE '%search%'）
        - space_id：s.space_id = space_id
        - source：领域空间名（sp.name = source）
        - status_filter：'published' 仅返回已发布且未停用，'stopped' 仅返回已停用，
          'unpublished' 仅返回未发布
        """
        tenant_id = require_tenant(tenant_id)

        params: dict = {"tenant_id": tenant_id}
        where_clauses: list[str] = []

        if search:
            where_clauses.append("(s.name ILIKE :search OR p.tool ILIKE :search)")
            params["search"] = f"%{search}%"
        if space_id:
            where_clauses.append("s.space_id = :space_id")
            params["space_id"] = space_id
        if source:
            where_clauses.append("sp.name = :source")
            params["source"] = source
        if status_filter == "published":
            where_clauses.append("p.is_published = 1 AND p.stopped_at IS NULL")
        elif status_filter == "stopped":
            where_clauses.append("p.is_published = 1 AND p.stopped_at IS NOT NULL")
        elif status_filter == "unpublished":
            where_clauses.append("(p.is_published IS NULL OR p.is_published = 0)")

        return await self._query_services(tenant_id, where_clauses, params)

    async def _query_services(
        self,
        tenant_id: str,
        where_clauses: list[str],
        params: dict,
    ) -> list[dict]:
        """执行跨 schema 服务查询，统一解析 kb_names / kb_ids 聚合列。

        供 list_services（列表）与 get_service_detail（详情）共用。
        """
        sql = _SERVICE_BASE_SQL
        for clause in where_clauses:
            sql += f"\n              AND {clause}"
        sql += "\n            ORDER BY s.created_at DESC"

        result = await self.session.execute(sa_text(sql), params)

        output: list[dict] = []
        for row in result.all():
            row_dict = dict(row._mapping)
            # kbs 是成对结构，kb_ids / kb_names 由它派生：同序、同长，
            # 不再经过逗号拼串，KB 名称含逗号也不会被拆开。
            raw_kbs = row_dict.pop("kbs", None) or []
            kbs = [
                {"id": item.get("id") or "", "name": item.get("name") or ""}
                for item in raw_kbs
                if isinstance(item, dict) and item.get("id")
            ]
            row_dict["kbs"] = kbs
            row_dict["kb_ids"] = [item["id"] for item in kbs]
            row_dict["kb_names"] = [item["name"] for item in kbs]
            output.append(row_dict)
        return output

    async def get_service_detail(
        self, tenant_id: str, service_id: str, space_id: str
    ) -> Optional[dict]:
        """查询单个领域服务详情（跨 schema 聚合）。

        空间隔离：除租户与 service_id 外，还要求 ``s.space_id = space_id``。
        服务不存在、不属于该租户或不在指定空间时统一返回 None（由 service 层
        抛 ResourceNotFoundError，不泄露服务是否存在于其它空间）。
        """
        tenant_id = require_tenant(tenant_id)
        rows = await self._query_services(
            tenant_id,
            ["s.id = :service_id", "s.space_id = :space_id"],
            {"tenant_id": tenant_id, "service_id": service_id, "space_id": space_id},
        )
        return rows[0] if rows else None

    async def get_publish_status(
        self, tenant_id: str, service_id: str
    ) -> Optional[McpServicePublish]:
        """查询指定 service 的发布状态记录。

        返回 McpServicePublish | None。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(McpServicePublish).where(
                McpServicePublish.tenant_id == tenant_id,
                McpServicePublish.service_id == service_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_by_tool(
        self, tenant_id: str, tool: str
    ) -> Optional[McpServicePublish]:
        """按 tool 名查询当前租户的发布记录（用于同租户内 Tool 名唯一性校验）。

        返回 McpServicePublish | None。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(McpServicePublish).where(
                McpServicePublish.tenant_id == tenant_id,
                McpServicePublish.tool == tool,
            )
        )
        return result.scalar_one_or_none()

    async def save_tool_config(
        self,
        tenant_id: str,
        service_id: str,
        tool: str,
        tool_description: Optional[str],
    ) -> McpServicePublish:
        """保存服务的 MCP Tool 配置。

        已有发布记录则更新 tool / tool_description；否则创建 is_published=0 桩记录。
        返回更新后的 McpServicePublish。
        """
        tenant_id = require_tenant(tenant_id)
        existing = await self.get_publish_status(tenant_id, service_id)

        if existing:
            existing.tool = tool
            existing.tool_description = tool_description
            await self.session.flush()
            return existing

        record = McpServicePublish(
            id=_uuid.uuid4().hex,
            tenant_id=tenant_id,
            service_id=service_id,
            is_published=0,
            tool=tool,
            tool_description=tool_description,
            created_at=datetime.now(timezone.utc),
        )
        self.session.add(record)
        await self.session.flush()
        return record

    async def upsert_publish(
        self,
        tenant_id: str,
        service_id: str,
        published_by: str,
        is_published: int = 1,
    ) -> McpServicePublish:
        """插入或更新发布记录。

        返回更新后的 McpServicePublish 记录。
        """
        tenant_id = require_tenant(tenant_id)
        existing = await self.get_publish_status(tenant_id, service_id)

        if existing:
            existing.is_published = is_published
            existing.published_at = datetime.now(timezone.utc) if is_published else None
            existing.published_by = published_by
            # updated_at is auto-managed by onupdate=func.now() on the column
            await self.session.flush()
            return existing

        record = McpServicePublish(
            id=_uuid.uuid4().hex,
            tenant_id=tenant_id,
            service_id=service_id,
            is_published=is_published,
            published_at=datetime.now(timezone.utc) if is_published else None,
            published_by=published_by,
        )
        self.session.add(record)
        await self.session.flush()
        return record

    async def stop_service(
        self,
        tenant_id: str,
        service_id: str,
        stopped_by: str,
    ) -> Optional[McpServicePublish]:
        """停用已发布服务：仅 is_published=1 且 stopped_at IS NULL 时可停用。

        非法状态（不存在/未发布/已停用）返回 None，由 service 层抛 409。
        """
        tenant_id = require_tenant(tenant_id)
        existing = await self.get_publish_status(tenant_id, service_id)
        if existing is None:
            return None
        if existing.is_published != 1 or existing.stopped_at is not None:
            return None
        existing.stopped_at = datetime.now(timezone.utc)
        existing.stopped_by = stopped_by
        await self.session.flush()
        return existing

    async def start_service(
        self,
        tenant_id: str,
        service_id: str,
    ) -> Optional[McpServicePublish]:
        """启用已停用服务：仅 is_published=1 且 stopped_at IS NOT NULL 时可启用。

        非法状态（不存在/未发布/未停用）返回 None，由 service 层抛 409。
        """
        tenant_id = require_tenant(tenant_id)
        existing = await self.get_publish_status(tenant_id, service_id)
        if existing is None:
            return None
        if existing.is_published != 1 or existing.stopped_at is None:
            return None
        existing.stopped_at = None
        existing.stopped_by = None
        await self.session.flush()
        return existing

    async def ensure_publish_stubs(
        self, tenant_id: str, service_ids: list[str]
    ) -> int:
        """批量兜底 upsert 未发布服务桩记录（DS-05 / K10）。

        对 knowledge_base 存在但 platform.mcp_service_publish 无记录的服务，
        写 is_published=0 桩记录（published_at/published_by 均为空）。
        一次 select 预查缺桩集合，避免逐条 get_publish_status 的 N+1；
        复用 UNIQUE(tenant_id, service_id) 兜底幂等。

        返回本次新增的桩记录数量。
        """
        tenant_id = require_tenant(tenant_id)
        if not service_ids:
            return 0

        result = await self.session.execute(
            select(McpServicePublish.service_id).where(
                McpServicePublish.tenant_id == tenant_id,
                McpServicePublish.service_id.in_(service_ids),
            )
        )
        existing_ids = set(result.scalars().all())

        missing = [sid for sid in service_ids if sid not in existing_ids]
        if not missing:
            return 0

        # 并发安全：INSERT ... ON CONFLICT (tenant_id, service_id) DO NOTHING。
        # 两个 list_services 并发看到同一缺桩服务、或与 sync/publish 竞争时，
        # 唯一约束冲突被 DO NOTHING 吸收，不抛 unique_violation；returning 只回
        # 实际插入的行，保证返回计数精确。
        insert_stmt = (
            pg_insert(McpServicePublish)
            .values([
                {
                    "id": _uuid.uuid4().hex,
                    "tenant_id": tenant_id,
                    "service_id": sid,
                    "is_published": 0,
                    "published_at": None,
                    "published_by": None,
                    "created_at": datetime.now(timezone.utc),
                }
                for sid in missing
            ])
            .on_conflict_do_nothing(index_elements=["tenant_id", "service_id"])
            .returning(McpServicePublish.id)
        )
        insert_result = await self.session.execute(insert_stmt)
        return len(insert_result.scalars().all())

    async def ensure_system_service(self, tenant_id: str) -> McpServicePublish:
        """幂等 upsert 系统服务条目。service_type='system'、tool 固定、is_published=1。

        复用 get_publish_status 的 UNIQUE(tenant_id, service_id) 语义，
        「先查后插」实现幂等，不引入 ON CONFLICT / raw SQL。
        """
        tenant_id = require_tenant(tenant_id)
        existing = await self.get_publish_status(tenant_id, SYSTEM_SERVICE_ID)
        if existing is not None:
            return existing
        record = McpServicePublish(
            id=_uuid.uuid4().hex,
            tenant_id=tenant_id,
            service_id=SYSTEM_SERVICE_ID,
            is_published=1,
            published_at=None,
            published_by=None,
            tool=SYSTEM_SERVICE_TOOL,
            tool_description=SYSTEM_SERVICE_DESCRIPTION,
            service_type="system",
            created_at=datetime.now(timezone.utc),
        )
        self.session.add(record)
        await self.session.flush()
        return record

    async def count_kbs_per_service(
        self, tenant_id: str, service_ids: list[str]
    ) -> dict[str, dict]:
        """批量查询每个 service 的 KB 数量和名称列表。

        跨 schema，使用 sa.text() 原始 SQL。
        返回 {service_id: {"cnt": int, "kb_names": [str]}}。
        """
        tenant_id = require_tenant(tenant_id)
        if not service_ids:
            return {}

        result = await self.session.execute(
            sa_text("""
                SELECT
                    skb.service_id,
                    COUNT(DISTINCT skb.kb_id)::int AS cnt,
                    ARRAY_AGG(ki.name ORDER BY skb.kb_id) AS kb_names
                FROM knowledge_base.service_knowledge_bases skb
                JOIN knowledge_base.knowledge_info ki
                    ON skb.kb_id = ki.id AND ki.is_deleted = 0
                WHERE skb.service_id = ANY(:service_ids)
                  AND skb.tenant_id = :tenant_id
                  AND skb.is_deleted = 0
                GROUP BY skb.service_id
            """),
            {"service_ids": service_ids, "tenant_id": tenant_id},
        )

        out: dict[str, dict] = {}
        for row in result.all():
            service_id_val = row.service_id
            out[service_id_val] = {
                "cnt": row.cnt,
                "kb_names": list(row.kb_names) if row.kb_names else [],
            }
        return out

    async def get_domain_services(self, tenant_id: str) -> dict[str, str]:
        """读取 knowledge_base.services 获取当前租户所有 domain service。

        跨 schema 只读查询，使用 sa.text()。
        返回 {service_id: name} 字典。
        """
        tenant_id = require_tenant(tenant_id)

        result = await self.session.execute(
            sa_text("""
                SELECT id, name
                FROM knowledge_base.services
                WHERE tenant_id = :tenant_id AND is_deleted = 0
            """),
            {"tenant_id": tenant_id},
        )
        return {row[0]: row[1] for row in result.all()}

    async def get_authorized_keys(
        self, tenant_id: str, service_id: str
    ) -> list[tuple[McpKey, str]]:
        """查询指定领域服务已授权的 Key 列表（platform schema 内 ORM join）。

        join platform.mcp_keys 与 platform.mcp_key_service_mappings：
        - 仅返回未软删（is_deleted=0）且属于当前租户的 Key
        - 返回 (McpKey, permission_level) 元组，status 由 service 层派生

        不涉及跨 schema，直接用 ORM 即可（两表同属 platform schema）。
        """
        tenant_id = require_tenant(tenant_id)
        result = await self.session.execute(
            select(McpKey, McpKeyServiceMapping.permission_level)
            .join(
                McpKeyServiceMapping,
                McpKeyServiceMapping.mcp_key_id == McpKey.id,
            )
            .where(
                McpKeyServiceMapping.service_id == service_id,
                McpKey.tenant_id == tenant_id,
                McpKey.is_deleted == 0,
            )
            .order_by(McpKey.created_at.desc())
        )
        return [(row[0], row[1]) for row in result.all()]
