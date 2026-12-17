"""统一工具视图（设计 §3 / §7.2）：只读合并视图 + 五个独立运行状态。

UnifiedToolRef 只承载身份；运行状态只出现在这里，不合并成单一 executable 布尔。
"""
from __future__ import annotations

from typing import Any, Optional

# kind → runner（系统能力；CRUD 不可传入，见 §7.2）
RUNNER_REGISTRY = {
    "http": "tool_runtime.api",
    "echo": "tool_runtime.echo",
    "vision": "vision_runtime.vision",
    "ocr": "vision_runtime.ocr",
    "model": "model_runtime.chat",
    "code": "code_runtime.code",
}


def runner_available(kind: str) -> bool:
    """kind 是否有 runner（由 RUNNER_REGISTRY 派生；skill 无执行器 → False）。"""
    return (kind or "http").strip().lower() in RUNNER_REGISTRY


def compute_configured(
    kind: str, capability: Optional[dict] = None, runtime: Optional[dict] = None,
    has_secret: bool = False,
) -> bool:
    """配置是否完整且通过校验（实时派生；不落库）。"""
    from jonex_core.common.model_runtime import validate_tool_capability  # noqa: PLC0415
    from jonex_core.common.tool_runtime import requires_secret, validate_runtime  # noqa: PLC0415

    k = (kind or "http").strip().lower()
    try:
        if k in ("http", "echo"):
            rt = validate_runtime(runtime) if runtime else None
            if not rt:
                return False
            if requires_secret(rt) and not has_secret:
                return False
            return True
        if k == "code":
            from jonex_core.common.code_runtime import validate_code_capability  # noqa: PLC0415

            validate_code_capability(capability or {})
            return True
        if k in ("vision", "ocr", "model"):
            cap = validate_tool_capability(k, capability or {})
            if k == "model":
                auth = ((cap.get("model") or {}).get("auth") or {})
                if (auth.get("type") or "none") != "none" and not has_secret:
                    return False
            return True
        # skill：纯登记，无执行配置
        return True
    except Exception:  # noqa: BLE001 — 校验失败 = 配置不完整
        return False


def build_run_state(
    kind: str, *, configured: bool, enabled: bool, resolved_for_kb: Optional[bool] = None,
    last_test_status: str = "", last_test_config_shape_hash: str = "",
    config_shape_hash: str = "",
) -> dict:
    """五运行状态。reachable 必须「最近一次测试成功」且「测的是当前配置」（shape hash 相等）。"""
    reachable = (
        (last_test_status or "") == "executed"
        and bool(last_test_config_shape_hash)
        and last_test_config_shape_hash == (config_shape_hash or "")
    )
    return {
        "runner_available": runner_available(kind),
        "configured": bool(configured),
        "reachable": bool(reachable),
        "enabled": bool(enabled),
        "resolved_for_kb": resolved_for_kb,
    }


AUDIT_REQUEST_KEYS = ("host", "request_bytes", "image_count", "mime_counts", "code_sha256", "language", "source_bytes")


def audit_fields(outcome: Optional[dict]) -> dict:
    """从执行结果取最小审计摘要（host / 字节 / 图片数 / MIME 计数；不含内容与凭据）。"""
    a = (outcome or {}).get("audit") or {}
    if not isinstance(a, dict):
        return {}
    return {k: a[k] for k in AUDIT_REQUEST_KEYS if k in a}


def test_state(
    *, last_test_status: str = "", last_test_config_shape_hash: str = "",
    config_shape_hash: str = "",
) -> str:
    """UI 用的测试态：untested / current（可达）/ stale（配置已变更，需重新测试）/ failed。"""
    status = (last_test_status or "").strip()
    if not status:
        return "untested"
    if status == "executed":
        if last_test_config_shape_hash and last_test_config_shape_hash == (config_shape_hash or ""):
            return "current"
        return "stale"
    return "failed"


__all__ = [
    "RUNNER_REGISTRY", "runner_available", "compute_configured", "build_run_state", "test_state",
    "AUDIT_REQUEST_KEYS", "audit_fields",
]
