"""Knowledge Base → business_domain 的工具侧调用（经 Sidecar，不跨 schema 直读）。

三个内部动作：resolve_catalog_tool / list_grantable_catalog_tools / run_catalog_tool。
失败码从 Sidecar 错误体解析：优先 details.reason，其次 message 的 "<reason>: …" 前缀
（business_domain 的 capability 不透传 details）。
"""
from __future__ import annotations

from typing import Any, Optional

from jonex_core.common.tool_resolve import RESOLVE_ERRORS, ToolResolveError, raise_resolve_error

_BD_CAPABILITY_ID = "business.business_domain.v1"


def reason_from_message(message: Any) -> Optional[str]:
    head = str(message or "").split(":", 1)[0].strip()
    return head if head in RESOLVE_ERRORS else None


async def _invoke(tenant_id: str, action: str, data: dict) -> dict:
    import httpx
    from jonex_core.common.config import get_config
    from jonex_core.common.sidecar_client import post_sidecar

    cfg = get_config()
    base = (cfg.SIDECAR_URL or "http://sidecar:8000").rstrip("/")
    # 连接/读分别设上限：Sidecar 被卡住时快速失败（attach 校验只 warn，不该拖 60s）
    timeout = httpx.Timeout(connect=3.0, read=20.0, write=10.0, pool=3.0)
    async with httpx.AsyncClient(
        base_url=base, headers={"X-API-Key": cfg.GATEWAY_API_KEY}, timeout=timeout,
    ) as http:
        resp = await post_sidecar(
            http,
            {
                "capability_id": _BD_CAPABILITY_ID,
                "payload": {"action": action, "data": data},
                "tenant_id": tenant_id,
            },
            tenant_id,
        )
    body = resp.json()
    if not body.get("success"):
        details = body.get("details") or {}
        reason = details.get("reason") or reason_from_message(body.get("message"))
        raise_resolve_error(reason or "tool_not_found", body.get("message"))
    return body.get("data") or {}


async def resolve_catalog_tool(tenant_id: str, tool_id: str) -> dict:
    return await _invoke(tenant_id, "resolve_catalog_tool", {"tool_id": tool_id})


async def list_grantable_catalog_tools(tenant_id: str) -> dict:
    return await _invoke(tenant_id, "list_grantable_catalog_tools", {})


async def run_catalog_tool(
    tenant_id: str, tool_id: str, arguments: dict, context: Optional[dict] = None,
) -> dict:
    return await _invoke(tenant_id, "run_catalog_tool", {
        "tool_id": tool_id,
        "arguments": arguments or {},
        "context": context or {},
    })


async def find_catalog_tool_by_name(tenant_id: str, tool_name: str) -> Optional[dict]:
    """兼容期桥：旧绑定只有 tool_name 时，从可引用清单里按名字找（不碰跨 schema SQL）。"""
    data = await list_grantable_catalog_tools(tenant_id)
    for item in data.get("items") or []:
        if item.get("tool_name") == tool_name and item.get("scope") == "platform":
            return item
    return None


__all__ = [
    "resolve_catalog_tool", "list_grantable_catalog_tools", "run_catalog_tool",
    "find_catalog_tool_by_name", "reason_from_message",
]
