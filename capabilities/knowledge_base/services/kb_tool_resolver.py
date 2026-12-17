"""知识库侧 resolver（设计 §5.3 · B3b）。

三个函数共用 ResolvedTool 形状；执行前必须重新调用（不复用编译期 target / 缓存）：
  resolve_kb_tool(tenant, kb, tool_id)                       → ResolvedTool（KB 自有工具）
  resolve_kb_tool_ref(tenant, kb, provider, tool_id, ref_id) → 引用行信息（校验归属与 enabled）
  resolve_bound_tool(tenant, kb, provider, tool_id, ref_id?) → ResolvedToolBinding（组合两侧）

provider=business_domain 时经 Sidecar 调 business_domain.resolve_catalog_tool，
绝不直接读 business_domain 的表（设计 §5.3）。
"""
from __future__ import annotations

import os
from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common import get_db_session
from jonex_core.common.sidecar_client import post_sidecar
from jonex_core.common.tool_ref import (
    KIND_HTTP,
    PROVIDER_BUSINESS_DOMAIN,
    PROVIDER_KNOWLEDGE_BASE,
    ResolvedTool,
    ResolvedToolBinding,
    SCOPE_KB,
    canonical_shape_hash,
)
from jonex_core.common.tool_resolve import (
    RESOLVE_ERRORS,
    ToolResolveError,
    check_params_override_schema,
    REFERENCE_DISABLED,
    REFERENCE_MISMATCH,
    REFERENCE_MISSING,
    TOOL_DISABLED,
    TOOL_NOT_FOUND,
    raise_resolve_error,
)

from capabilities.knowledge_base.models.kb_tool import KbTool
from capabilities.knowledge_base.repository.kb_tool_ref_repository import KbToolRefRepository

_BD_CAPABILITY_ID = "business.business_domain.v1"


def kb_tool_to_resolved(obj: KbTool) -> dict:
    """KB 自有工具 → ResolvedTool（纯函数）。凭据不入结果。"""
    capability = dict(obj.capability_json or {})
    return ResolvedTool(
        provider=PROVIDER_KNOWLEDGE_BASE,
        tool_id=obj.id,
        scope=SCOPE_KB,
        owner_id=obj.knowledge_base_id,
        kind=obj.kind or KIND_HTTP,
        tool_name=obj.tool_name,
        name=obj.name or "",
        description=obj.description or "",
        runtime_config=dict(obj.runtime or {}),
        capability=capability,
        input_schema=dict(obj.input_schema or {}),
        output_schema=dict(obj.output_schema or {}),
        read_only=obj.read_only is True,
        enabled=bool(obj.enabled),
        config_shape_hash=canonical_shape_hash(
            obj.kind or KIND_HTTP, capability, obj.input_schema or {},
        ),
        last_test_at=obj.last_test_at.isoformat() if obj.last_test_at else None,
        last_test_status=obj.last_test_status or "",
        last_test_error_code=obj.last_test_error_code or "",
        last_test_duration_ms=obj.last_test_duration_ms,
        last_test_config_shape_hash=obj.last_test_config_shape_hash or "",
    ).to_dict()


def shape_of_kb_tool(obj: KbTool) -> str:
    return canonical_shape_hash(
        obj.kind or KIND_HTTP, obj.capability_json or {}, obj.input_schema or {},
    )


def check_reference_row(
    ref: Any, *, tenant_id: str, kb_id: str, provider: str, tool_id: str,
) -> None:
    """引用行归属与状态校验（纯函数）。"""
    if ref is None:
        raise_resolve_error(REFERENCE_MISSING, f"no kb_tool_ref for {tool_id}")
    if (ref.tenant_id != tenant_id or ref.knowledge_base_id != kb_id
            or (ref.tool_provider or PROVIDER_BUSINESS_DOMAIN) != provider
            or ref.tool_id != tool_id):
        raise_resolve_error(REFERENCE_MISMATCH, "reference does not match target")
    if not ref.enabled:
        raise_resolve_error(REFERENCE_DISABLED, "reference disabled")


async def resolve_kb_tool(tenant_id: str, kb_id: str, tool_id: str) -> dict:
    async with get_db_session() as session:
        obj = (await session.execute(
            select(KbTool).where(
                KbTool.id == tool_id,
                KbTool.tenant_id == tenant_id,
                KbTool.knowledge_base_id == kb_id,
                KbTool.is_deleted == 0,
            )
        )).scalars().first()
        if obj is None:
            raise_resolve_error(TOOL_NOT_FOUND, f"kb tool not found: {tool_id}")
        if not obj.enabled:
            raise_resolve_error(TOOL_DISABLED, f"kb tool disabled: {tool_id}")
        return kb_tool_to_resolved(obj)


async def resolve_kb_tool_ref(
    tenant_id: str, kb_id: str, provider: str, tool_id: str, reference_id: Optional[str],
) -> dict:
    if provider == PROVIDER_KNOWLEDGE_BASE:
        raise_resolve_error(REFERENCE_MISMATCH, "knowledge_base tools take no reference")
    if not reference_id:
        raise_resolve_error(REFERENCE_MISSING, "reference_id is required for business_domain tools")
    async with get_db_session() as session:
        repo = KbToolRefRepository(session)
        ref = await repo.get_active_by_id(tenant_id, kb_id, reference_id)
    # 引用不存在 / 跨库 / 跨租户 一律 reference_missing（不泄露另一租户是否存在该 ref）
    check_reference_row(ref, tenant_id=tenant_id, kb_id=kb_id, provider=provider, tool_id=tool_id)
    return {
        "reference_id": ref.id,
        "params_override": dict(ref.params_override or {}),
        "enabled": bool(ref.enabled),
    }


def _reason_from_message(message: Any) -> Optional[str]:
    """从 "<reason>: detail" 形式的消息里取出解析失败码（不认识就返回 None）。"""
    head = str(message or "").split(":", 1)[0].strip()
    return head if head in RESOLVE_ERRORS else None


async def _catalog_tool_via_sidecar(tenant_id: str, tool_id: str) -> dict:
    """经 Sidecar 调 business_domain.resolve_catalog_tool（不跨 schema 直读）。"""
    from . import bd_tool_client

    return await bd_tool_client.resolve_catalog_tool(tenant_id, tool_id)


async def resolve_visible_tool(tenant_id: str, kb_id: str, tool_name: str) -> Optional[dict]:
    """可见性解析（设计 §5）：kb_tools → tenant（需 KB ref）→ platform（需 grant + KB ref）。

    用于选择器 / 名称建议 / 列表；**不要**用它决定已绑定工具的调用目标 —— 那必须走
    resolve_bound_tool（按不可变身份，不按名字重解析）。
    """
    from . import bd_tool_client
    from capabilities.knowledge_base.repository.kb_tool_repository import KbToolRepository

    async with get_db_session() as session:
        obj = await KbToolRepository(session).get_by_name(tenant_id, kb_id, tool_name)
    if obj is not None and obj.enabled:
        return kb_tool_to_resolved(obj)
    try:
        data = await bd_tool_client.list_grantable_catalog_tools(tenant_id)
    except Exception:  # noqa: BLE001 — 清单不可用按不可见处理
        return None
    candidates = [item for item in (data.get("items") or []) if item.get("tool_name") == tool_name]
    # 近者优先：tenant 排在 platform 前面
    candidates.sort(key=lambda item: 0 if item.get("scope") == "tenant" else 1)
    for item in candidates:
        async with get_db_session() as session:
            ref = await KbToolRefRepository(session).get_active(tenant_id, kb_id, item["tool_id"])
        if ref is None or not ref.enabled:
            continue
        try:
            bound = await resolve_bound_tool(
                tenant_id, kb_id, PROVIDER_BUSINESS_DOMAIN, item["tool_id"], ref.id,
            )
            # 可见性解析返回「工具」本身（ResolvedTool），不是绑定
            return bound.get("tool")
        except ToolResolveError:
            continue
    return None


async def resolve_bound_tool(
    tenant_id: str, kb_id: str, provider: str, tool_id: str, reference_id: Optional[str] = None,
) -> dict:
    """执行前解析：返回 ResolvedToolBinding 的 dict 形式。

    参数白名单（v2.14）在这里校验：拿到 ResolvedTool.input_schema 之后才比对，
    未知键 → unknown_param，缺 schema → schema_missing，均不外呼。
    """
    if provider == PROVIDER_KNOWLEDGE_BASE:
        if reference_id:
            raise_resolve_error(REFERENCE_MISMATCH, "knowledge_base tools take no reference")
        tool = await resolve_kb_tool(tenant_id, kb_id, tool_id)
        return ResolvedToolBinding(tool=ResolvedTool(**tool)).to_dict()
    if provider != PROVIDER_BUSINESS_DOMAIN:
        raise_resolve_error(TOOL_NOT_FOUND, f"unknown provider: {provider}")
    ref = await resolve_kb_tool_ref(tenant_id, kb_id, provider, tool_id, reference_id)
    catalog = await _catalog_tool_via_sidecar(tenant_id, tool_id)
    tool = ResolvedTool(**{k: v for k, v in catalog.items() if k in ResolvedTool.__dataclass_fields__})
    check_params_override_schema(ref["params_override"], tool.input_schema)
    return ResolvedToolBinding(
        tool=tool,
        reference_id=ref["reference_id"],
        params_override=ref["params_override"],
    ).to_dict()


__all__ = [
    "resolve_kb_tool", "resolve_kb_tool_ref", "resolve_bound_tool", "resolve_visible_tool",
    "kb_tool_to_resolved", "shape_of_kb_tool", "check_reference_row",
]
