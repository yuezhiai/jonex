"""行为侧 catalog resolver（设计 §5.3 · B3a）。

对外两个内部 API：
  resolve_catalog_tool(tenant_id, tool_id)     → ResolvedTool（含 tenant grant 校验）
  list_grantable_catalog_tools(tenant_id)      → 可引用的目录工具摘要（不要求引用已存在）

只在 business_domain 内读 skill_catalog / tenant_skills —— knowledge_base 不再跨 schema 直读。
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common import get_db_session
from jonex_core.common.tool_ref import (
    KIND_HTTP,
    PROVIDER_BUSINESS_DOMAIN,
    ResolvedTool,
    SCOPE_PLATFORM,
    SCOPE_TENANT,
    canonical_shape_hash,
)
from jonex_core.common.tool_resolve import (
    GRANT_DISABLED,
    TENANT_MISMATCH,
    TOOL_DISABLED,
    TOOL_NOT_FOUND,
    raise_resolve_error,
)

from capabilities.business_domain.models.skill import SkillCatalog, TenantSkill


def _shape_hash(obj: SkillCatalog) -> str:
    return canonical_shape_hash(
        obj.kind or KIND_HTTP, obj.capability_json or {}, obj.input_schema_json or {},
    )


def to_resolved_tool(obj: SkillCatalog, *, grant_enabled: Optional[bool] = None) -> dict:
    """目录行 → ResolvedTool（纯函数，便于单测）。"""
    return ResolvedTool(
        provider=PROVIDER_BUSINESS_DOMAIN,
        tool_id=obj.id,
        scope=obj.scope or SCOPE_PLATFORM,
        owner_id=obj.owner_id or "",
        kind=obj.kind or KIND_HTTP,
        tool_name=obj.tool_name,
        name=obj.name or "",
        description=obj.description or "",
        runtime_config=dict(obj.capability_json or {}),
        capability=dict(obj.capability_json or {}),
        input_schema=dict(obj.input_schema_json or {}),
        output_schema=dict(obj.output_schema_json or {}),
        read_only=(obj.capability_json or {}).get("read_only") is True,
        enabled=(obj.status == "published"),
        config_shape_hash=_shape_hash(obj),
        last_test_at=obj.last_test_at.isoformat() if getattr(obj, "last_test_at", None) else None,
        last_test_status=getattr(obj, "last_test_status", "") or "",
        last_test_error_code=getattr(obj, "last_test_error_code", "") or "",
        last_test_duration_ms=getattr(obj, "last_test_duration_ms", None),
        last_test_config_shape_hash=getattr(obj, "last_test_config_shape_hash", "") or "",
    ).to_dict()


def check_grant(obj: SkillCatalog, tenant_id: str, grant_enabled: Optional[bool]) -> None:
    """作用域与租户授权判定（纯函数）：不过就抛对应失败码。"""
    scope = obj.scope or SCOPE_PLATFORM
    if scope == SCOPE_TENANT:
        if (obj.owner_id or "") != tenant_id:
            raise_resolve_error(TENANT_MISMATCH, "tenant tool owned by another tenant")
        return
    # platform：必须本租户已启用
    if grant_enabled is not True:
        raise_resolve_error(GRANT_DISABLED, "platform tool is not enabled for this tenant")


async def _grant_enabled(session, tenant_id: str, skill_id: str) -> bool:
    row = (await session.execute(
        select(TenantSkill.status).where(
            TenantSkill.tenant_id == tenant_id,
            TenantSkill.skill_id == skill_id,
            TenantSkill.is_deleted == 0,
        )
    )).first()
    return bool(row and (row[0] or "") == "enabled")


async def resolve_catalog_tool(tenant_id: str, tool_id: str) -> dict:
    """按不可变身份解析一个目录工具（含 grant 校验）。"""
    if not tool_id:
        raise_resolve_error(TOOL_NOT_FOUND, "tool_id required")
    async with get_db_session() as session:
        obj = (await session.execute(
            select(SkillCatalog).where(
                SkillCatalog.id == tool_id,
                SkillCatalog.is_deleted == 0,
            )
        )).scalars().first()
        if obj is None:
            raise_resolve_error(TOOL_NOT_FOUND, f"catalog tool not found: {tool_id}")
        grant = None
        if (obj.scope or SCOPE_PLATFORM) == SCOPE_PLATFORM:
            grant = await _grant_enabled(session, tenant_id, obj.id)
        check_grant(obj, tenant_id, grant)
        if (obj.status or "") != "published":
            raise_resolve_error(TOOL_DISABLED, f"catalog tool disabled: {tool_id}")
        return to_resolved_tool(obj, grant_enabled=grant)


def summarize(obj: SkillCatalog) -> dict:
    return {
        "tool_id": obj.id,
        "tool_name": obj.tool_name,
        "name": obj.name or "",
        "scope": obj.scope or SCOPE_PLATFORM,
        "owner_id": obj.owner_id or "",
        "kind": obj.kind or KIND_HTTP,
        "input_schema": obj.input_schema_json or {},
        "read_only": (obj.capability_json or {}).get("read_only") is True,
        "config_shape_hash": _shape_hash(obj),
    }


async def list_grantable_catalog_tools(tenant_id: str) -> dict:
    """可被本租户 KB 引用的目录工具：platform（本租户已启用）+ tenant（自己的）。"""
    async with get_db_session() as session:
        platform_rows = (await session.execute(
            select(SkillCatalog).join(
                TenantSkill,
                (TenantSkill.skill_id == SkillCatalog.id)
                & (TenantSkill.tenant_id == tenant_id)
                & (TenantSkill.status == "enabled")
                & (TenantSkill.is_deleted == 0),
            ).where(
                SkillCatalog.is_deleted == 0,
                SkillCatalog.status == "published",
                SkillCatalog.scope == SCOPE_PLATFORM,
            )
        )).scalars().all()
        tenant_rows = (await session.execute(
            select(SkillCatalog).where(
                SkillCatalog.is_deleted == 0,
                SkillCatalog.status == "published",
                SkillCatalog.scope == SCOPE_TENANT,
                SkillCatalog.owner_id == tenant_id,
            )
        )).scalars().all()
    items = [summarize(r) for r in platform_rows] + [summarize(r) for r in tenant_rows]
    return {"items": items, "total": len(items)}


__all__ = [
    "resolve_catalog_tool", "list_grantable_catalog_tools",
    "to_resolved_tool", "check_grant", "summarize",
]
