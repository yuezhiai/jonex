"""统一工具解析的失败码（设计 v2.14 §5.1）。

解析一律 fail closed：返回这些码，绝不回退到同名工具。
"""
from __future__ import annotations

from typing import Optional

from jonex_core.common.exceptions import InvalidParameterError

TOOL_NOT_FOUND = "tool_not_found"
TOOL_DISABLED = "tool_disabled"
GRANT_DISABLED = "grant_disabled"
TENANT_MISMATCH = "tenant_mismatch"
REFERENCE_MISSING = "reference_missing"
REFERENCE_MISMATCH = "reference_mismatch"
REFERENCE_DISABLED = "reference_disabled"
KIND_MISMATCH = "kind_mismatch"
SCHEMA_MISSING = "schema_missing"
UNKNOWN_PARAM = "unknown_param"
TOOL_TARGET_MISSING = "tool_target_missing"

RESOLVE_ERRORS = (
    TOOL_NOT_FOUND, TOOL_DISABLED, GRANT_DISABLED, TENANT_MISMATCH,
    REFERENCE_MISSING, REFERENCE_MISMATCH, REFERENCE_DISABLED,
    KIND_MISMATCH, SCHEMA_MISSING, UNKNOWN_PARAM, TOOL_TARGET_MISSING,
)


class ToolResolveError(InvalidParameterError):
    """解析失败：message 里带稳定失败码，调用方据此降级。"""

    def __init__(self, reason: str, message: Optional[str] = None, **details):
        super().__init__(
            message=f"{reason}: {message}" if message else reason,
            details={"reason": reason, **(details or {})},
        )
        # 注意：不能写 self.code —— 那是 JonexException 的整型错误码（1001），
        # 覆盖成字符串会让响应序列化失败（Sidecar 的 InvokeResult 要求 code 为 int）
        self.reason = reason


def raise_resolve_error(code: str, message: Optional[str] = None, **details) -> None:
    raise ToolResolveError(code, message, **details)


def emit_compat_read(*, tenant_id: str, service_name: str, tool_name: str,
                     tool_id: Optional[str] = None, knowledge_base_id: Optional[str] = None,
                     request_id: Optional[str] = None) -> None:
    """兼容期按名字解析的埋点：写一条审计（compat_read），阶段 C 后应归零。"""
    try:
        from jonex_core.common.audit import schedule_emit  # noqa: PLC0415
        from jonex_core.common.tool_invocation import tool_audit_entry  # noqa: PLC0415

        schedule_emit(tool_audit_entry(
            tenant_id=tenant_id, action="tool_compat_read", service_name=service_name,
            status="compat_read", tool_name=tool_name, tool_source="platform",
            request_id=request_id, resource="tool",
            request_params={
                "compat_read": True, "knowledge_base_id": knowledge_base_id,
                "tool_id": tool_id,
            },
        ))
    except Exception:  # noqa: BLE001 — 埋点失败不影响主流程
        pass


def check_params_override_schema(params_override: dict, input_schema: dict) -> None:
    """执行前的 params_override 白名单校验（设计 v2.14：创建时不比对 schema）。"""
    override = params_override or {}
    if not override:
        return
    if not isinstance(input_schema, dict) or not input_schema:
        raise_resolve_error(SCHEMA_MISSING, "tool has no input_schema to validate params_override")
    properties = input_schema.get("properties")
    allowed = set(properties.keys()) if isinstance(properties, dict) else set()
    unknown = sorted(k for k in override.keys() if k not in allowed)
    if unknown:
        raise_resolve_error(UNKNOWN_PARAM, ",".join(unknown), unknown=unknown)


__all__ = [
    "TOOL_NOT_FOUND", "TOOL_DISABLED", "GRANT_DISABLED", "TENANT_MISMATCH",
    "REFERENCE_MISSING", "REFERENCE_MISMATCH", "REFERENCE_DISABLED",
    "KIND_MISMATCH", "SCHEMA_MISSING", "UNKNOWN_PARAM", "TOOL_TARGET_MISSING",
    "RESOLVE_ERRORS", "ToolResolveError", "raise_resolve_error",
    "check_params_override_schema", "emit_compat_read",
]
