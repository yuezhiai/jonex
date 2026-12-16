"""行为侧：执行一个目录工具（business_domain 自己持有凭据）。

统一工具注册表设计 §6.1：provider=business_domain 的工具由 business_domain 自己执行，
凭据（capability_json.runtime_secret）不出本服务。knowledge_base 侧要用平台工具时，
一律经 Sidecar 调 run_catalog_tool（内部动作），不再跨 schema 读 capability_json。

执行前必过 resolve_catalog_tool（含 tenant grant 校验）；审计带不可变身份（§10）。
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common import get_db_session
from jonex_core.common.tool_invocation import STATUS_TOOL_UNAVAILABLE, invoke_tool, tool_audit_entry
from jonex_core.common.tool_kinds import run_tool_by_kind
from jonex_core.common.tool_runtime import RUNTIME_TYPES
from jonex_core.common.tool_resolve import (
    KIND_MISMATCH,
    TOOL_NOT_FOUND,
    raise_resolve_error,
)

from capabilities.business_domain.models.skill import SkillCatalog
from capabilities.business_domain.services.catalog_tool_resolver import resolve_catalog_tool


async def _secret_of(tenant_id: str, tool_id: str) -> Optional[str]:
    async with get_db_session() as session:
        row = (await session.execute(
            select(SkillCatalog.capability_json).where(
                SkillCatalog.id == tool_id,
                SkillCatalog.is_deleted == 0,
            )
        )).first()
    cap = (row[0] if row else None) or {}
    return cap.get("runtime_secret")


def _audit_summary_of(outcome: dict) -> dict:
    from jonex_core.common.tool_view import audit_fields  # noqa: PLC0415

    return audit_fields(outcome)


def _audit_identity(tool: dict, context: Optional[dict] = None) -> dict:
    """审计身份字段（§10）：只放身份与形状指纹，绝不放凭据/参数值。"""
    return {
        "tool_provider": tool.get("provider"),
        "tool_id": tool.get("tool_id"),
        "tool_scope": tool.get("scope"),
        "owner_id": tool.get("owner_id"),
        "reference_id": (context or {}).get("reference_id"),
        "config_shape_hash": tool.get("config_shape_hash"),
    }


async def run_catalog_tool(
    tenant_id: str,
    tool_id: str,
    arguments: dict,
    context: Optional[dict] = None,
    *,
    timeout_cap: Optional[float] = None,
    max_output_chars: Optional[int] = None,
) -> dict:
    """解析（含 grant 校验）→ 取本服务凭据 → invoke_tool → 带身份审计。"""
    tool = await resolve_catalog_tool(tenant_id, tool_id)
    kind = str(tool.get("kind") or "http")
    capability = tool.get("capability") or {}
    # runtime_config 是整份非密钥 capability；http/echo 的可执行运行时在 capability["runtime"]
    runtime = capability.get("runtime") if isinstance(capability.get("runtime"), dict) else {}
    if kind == "skill":
        # skill（制品类）没有 runner：按「工具不可用」返回（设计 §7.1）
        return {"status": STATUS_TOOL_UNAVAILABLE, "ok": False, "error": "no_runner"}
    if kind in ("http", "echo"):
        # 没有可执行运行时（如 MCP 制品类 skill）按「工具不可用」返回，不落到 invoke_tool 的参数错误
        if str(runtime.get("type") or "") not in RUNTIME_TYPES:
            return {"status": STATUS_TOOL_UNAVAILABLE, "ok": False, "error": "no_runtime"}
    secret = await _secret_of(tenant_id, tool_id)
    ctx = dict(context or {})
    ctx.setdefault("tenant_id", tenant_id)
    ctx.setdefault("tool_name", tool.get("tool_name"))
    ctx.setdefault("tool_source", "platform")
    outcome = await run_tool_by_kind(
        kind, tool.get("capability") or {}, runtime, secret, tool.get("input_schema") or {},
        arguments or {}, ctx, timeout_cap=timeout_cap, max_output_chars=max_output_chars,
    )
    try:
        schedule_emit(tool_audit_entry(
            tenant_id=tenant_id, action="run_catalog_tool", service_name="business_domain",
            status=str(outcome.get("status") or ""),
            tool_name=tool.get("tool_name"), tool_source="platform",
            request_id=ctx.get("request_id"),
            duration_ms=outcome.get("duration_ms"),
            request_params={**_audit_identity(tool, ctx), **_audit_summary_of(outcome)},
        ))
    except Exception:  # noqa: BLE001 — 审计失败不影响执行结果
        pass
    return outcome


from jonex_core.common.audit import schedule_emit  # noqa: E402  (避免顶部循环: audit 依赖较多)


__all__ = ["run_catalog_tool"]
