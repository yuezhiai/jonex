"""审计日志资源名称富化器

根据 resource_type 和 resource_id 从对应 DB 表查询资源实例的显示名称，
为审计日志列表提供 resources 字段的富化（resource_name）。

查询按资源表的实际列做租户 / 知识库隔离：带 tenant_id 的表必须带租户条件；
带 knowledge_base_id 的表在审计入参提供 knowledge_base_id 时进一步收窄；
仍出现同名资源 ID 多结果时宁可不富化，也不跨租户 / 跨 KB 串名。

使用方式:
    from jonex_core.common.audit_resource_enricher import ResourceNameEnricher

    enricher = ResourceNameEnricher(session)
    await enricher.enrich_batch(items)  # 原地设置 item.resource_name
"""

import json
import re
from typing import Any, Dict, List, Optional

from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from jonex_core.common.audit_enums import (
    _RESOURCE_NAME_LOOKUP,
    _RESOURCE_NAME_SCOPE,
)

#: SQL 标识符白名单（schema / table / 列名）。
#: ``_RESOURCE_NAME_LOOKUP`` 是唯一来源，禁止从请求或外部注册表扩展；即使映射表
#: 被误改，非标识符值也会被这里拒绝（fail-closed，跳过富化而不是拼进 SQL）。
_SQL_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _safe_lookup(resource_type: Optional[str]) -> Optional[tuple]:
    lookup = _RESOURCE_NAME_LOOKUP.get(resource_type or "")
    if not lookup or len(lookup) != 4:
        return None
    if not all(
        isinstance(part, str) and _SQL_IDENTIFIER_RE.fullmatch(part)
        for part in lookup
    ):
        return None
    return lookup


def _safe_scope(resource_type: Optional[str]) -> Optional[tuple]:
    """返回 (tenant_col, kb_col)，列名同样过标识符白名单。"""
    scope = _RESOURCE_NAME_SCOPE.get(resource_type or "", (None, None))
    if not isinstance(scope, tuple) or len(scope) != 2:
        return None
    tenant_col, kb_col = scope
    for column in (tenant_col, kb_col):
        if column is None:
            continue
        if not isinstance(column, str) or not _SQL_IDENTIFIER_RE.fullmatch(column):
            return None
    return scope


def _extract_tenant_id(item: Any) -> Optional[str]:
    value = getattr(item, "tenant_id", None)
    if value is not None and str(value).strip():
        return str(value).strip()
    params = getattr(item, "request_params", None)
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (TypeError, ValueError):
            params = None
    if isinstance(params, dict):
        fallback = params.get("tenant_id")
        if isinstance(fallback, str) and fallback.strip():
            return fallback.strip()
    return None


def _extract_kb_id(item: Any) -> Optional[str]:
    """优先取条目自身 knowledge_base_id，其次取 request_params 里的定位字段。"""
    direct = getattr(item, "knowledge_base_id", None)
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    params = getattr(item, "request_params", None)
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except (TypeError, ValueError):
            params = None
    if isinstance(params, dict):
        value = params.get("knowledge_base_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _iter_name_rows(result) -> list[tuple]:
    """把查询结果统一成 (id, name) 列表，兼容 SQLAlchemy Result 与测试假对象。"""
    if hasattr(result, "all"):
        rows = result.all()
    else:
        rows = list(result or [])
    pairs: list[tuple] = []
    for row in rows:
        if row is None:
            continue
        try:
            pairs.append((row[0], row[1]))
        except (IndexError, TypeError, KeyError):
            continue
    return pairs


class ResourceNameEnricher:
    """根据 resource_type 和 resource_id 从 DB 查询资源显示名称。

    使用 _RESOURCE_NAME_LOOKUP 字典定位 (schema, table, id_column, name_column)，
    并结合 _RESOURCE_NAME_SCOPE 的 tenant / knowledge_base 列做隔离查询。
    支持单条 (enrich) 和批量 (enrich_batch) 两种查询模式。
    """

    def __init__(self, session: AsyncSession):
        self.session = session

    async def _fetch_names(
        self,
        resource_type: str,
        resource_ids: List[str],
        *,
        tenant_id: Optional[str] = None,
        knowledge_base_id: Optional[str] = None,
    ) -> Dict[str, str]:
        if not resource_ids:
            return {}
        lookup = _safe_lookup(resource_type)
        scope = _safe_scope(resource_type)
        if not lookup or scope is None:
            return {}

        schema, table, id_col, name_col = lookup
        tenant_col, kb_col = scope
        # 带租户列的表没有租户上下文时直接放弃富化，不能退化成全表查询。
        if tenant_col and not tenant_id:
            return {}

        # ⚠️ resource_id 在 audit_logs 里是 VARCHAR，而部分资源表主键是 BIGINT
        # （platform.*）。直接把字符串绑到 BIGINT 列上，asyncpg 会拒绝
        # （invalid input for query argument: expected int, got str）并让整个
        # 审计列表 500。统一按文本比较，两种主键类型都成立；代价是放弃 id 索引，
        # 但富化只针对单页 ≤100 条记录，可接受。
        placeholders = ", ".join(f":rid_{i}" for i in range(len(resource_ids)))
        params: Dict[str, Any] = {
            f"rid_{i}": rid for i, rid in enumerate(resource_ids)
        }
        conditions = [f"CAST({id_col} AS TEXT) IN ({placeholders})"]
        if tenant_col:
            conditions.append(f"{tenant_col} = :tenant_id")
            params["tenant_id"] = tenant_id
        if kb_col and knowledge_base_id:
            conditions.append(f"{kb_col} = :kb_id")
            params["kb_id"] = knowledge_base_id
        query = sa_text(
            f"SELECT {id_col}, {name_col} FROM {schema}.{table} "
            f"WHERE " + " AND ".join(conditions)
        )
        result = await self.session.execute(query, params)

        names_by_id: Dict[str, set] = {}
        for rid, raw_name in _iter_name_rows(result):
            if raw_name is None:
                continue
            names_by_id.setdefault(str(rid), set()).add(str(raw_name))
        # 同一 ID 命中多个不同名称（如未带 KB 上下文的同名 code）时放弃富化，
        # 避免把别的租户 / KB 的名称安到当前审计记录上。
        return {
            rid: next(iter(names))
            for rid, names in names_by_id.items()
            if len(names) == 1
        }

    async def enrich(
        self,
        resource_type: Optional[str],
        resource_id: Optional[str],
        *,
        tenant_id: Optional[str] = None,
        knowledge_base_id: Optional[str] = None,
    ) -> Optional[str]:
        """查询单个资源的显示名称。

        Args:
            resource_type: 资源类型（如 "space", "document"）
            resource_id: 资源 ID
            tenant_id: 所属租户（带租户列的资源必填）
            knowledge_base_id: 知识库上下文（可选，进一步收窄 KB 级资源）

        Returns:
            显示名称，无映射、无上下文或无法唯一确定时返回 None
        """
        if not resource_type or not resource_id:
            return None
        names = await self._fetch_names(
            resource_type,
            [str(resource_id)],
            tenant_id=str(tenant_id).strip() if tenant_id is not None else None,
            knowledge_base_id=(
                str(knowledge_base_id).strip() if knowledge_base_id is not None
                else None
            ),
        )
        return names.get(str(resource_id))

    async def enrich_batch(self, items: List[Any]) -> None:
        """批量查询资源显示名称并原地设置 item.resource_name。

        Args:
            items: 包含 resource / resource_id 属性的对象列表，
                   每个对象会被原地设置 resource_name 属性。
                   资源类型不匹配、缺少隔离上下文或查询不到时不设置（保持 None）。
        """
        if not items:
            return

        # 按 (resource_type, tenant_id, knowledge_base_id) 分组批量查询。
        groups: Dict[tuple, List[Any]] = {}
        for item in items:
            rt = getattr(item, "resource", None)
            rid = getattr(item, "resource_id", None)
            if rt and rid is not None and str(rid) != "":
                key = (
                    rt,
                    _extract_tenant_id(item) or "",
                    _extract_kb_id(item) or "",
                )
                groups.setdefault(key, []).append(item)

        for (resource_type, tenant_id, kb_id), group in groups.items():
            if not _safe_lookup(resource_type):
                continue
            resource_ids = list(
                {str(getattr(it, "resource_id")) for it in group}
            )
            name_map = await self._fetch_names(
                resource_type,
                resource_ids,
                tenant_id=tenant_id or None,
                knowledge_base_id=kb_id or None,
            )
            # 原地设置 resource_name（多结果歧义项已在 _fetch_names 丢弃）
            for item in group:
                rid = str(getattr(item, "resource_id"))
                if rid in name_map:
                    item.resource_name = name_map[rid]
