"""代码工具（kind=code）的内核运行时：保存期校验 + 经 Sidecar 调 code-runner 沙箱执行。

- 脚本契约：`def run(args) -> dict`（Python） / `function run(args)`（JavaScript）
- 执行一律交给独立沙箱容器（business.code_runner.v1），本进程不执行任何用户代码
- 只做数据变换：无网络、无凭据、无数据库；arguments 经过 input_schema 校验后传入
"""
from __future__ import annotations

import hashlib
from typing import Any, Optional

CODE_CAPABILITY_ID = "business.code_runner.v1"
LANGUAGES = ("python", "javascript")
MAX_SOURCE_BYTES = 64 * 1024
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 10000


def _bad(message: str, reason: str = "invalid_code") -> Exception:
    from jonex_core.common.exceptions import InvalidParameterError  # noqa: PLC0415

    return InvalidParameterError(message=message, details={"reason": reason})


def validate_code_capability(capability: Any) -> dict:
    """保存期校验 capability.code = {language, source}；Python 做语法检查。"""
    if not isinstance(capability, dict):
        raise _bad("capability 必须是对象", "invalid_capability")
    code = capability.get("code")
    if not isinstance(code, dict):
        raise _bad("code 工具需要 capability.code = {language, source}")
    raw_language = str(code.get("language") or "python").strip().lower()
    if raw_language not in LANGUAGES:
        raise _bad(f"language 只能是 {'/'.join(LANGUAGES)}")
    source = code.get("source")
    if not isinstance(source, str) or not source.strip():
        raise _bad("code.source 不能为空")
    if len(source.encode("utf-8")) > MAX_SOURCE_BYTES:
        raise _bad(f"code.source 不能超过 {MAX_SOURCE_BYTES} 字节")
    if raw_language == "python":
        try:
            compile(source, "<tool_code>", "exec")
        except SyntaxError as exc:
            raise _bad(f"Python 语法错误: {exc.msg} (line {exc.lineno})") from exc
    return {"language": raw_language, "source": source}


def code_digest(source: str) -> str:
    return hashlib.sha256((source or "").encode("utf-8")).hexdigest()


def _outcome(status: str, ok: bool, *, output=None, error: Optional[str] = None,
             duration_ms: int = 0, audit: Optional[dict] = None, extra: Optional[dict] = None) -> dict:
    out: dict = {"status": status, "ok": ok, "duration_ms": duration_ms}
    if ok:
        out["output"] = output
    else:
        out["error"] = error or "failed"
    if audit:
        out["audit"] = audit
    if extra:
        out.update(extra)
    return out


async def run_code(
    capability: dict, arguments: Optional[dict], context: Optional[dict] = None,
    *, timeout_ms: int = DEFAULT_TIMEOUT_MS,
) -> dict:
    """执行代码工具：经 Sidecar 调 code-runner 沙箱。返回 invoke_tool 同形 outcome。"""
    ctx = dict(context or {})
    try:
        code = validate_code_capability(capability or {})
    except Exception as exc:  # noqa: BLE001
        reason = (getattr(exc, "details", None) or {}).get("reason") or "invalid_code"
        return _outcome("failed", False, error=reason)
    audit = {
        "code_sha256": code_digest(code["source"]),
        "language": code["language"],
        "source_bytes": len(code["source"].encode("utf-8")),
    }
    tenant_id = str(ctx.get("tenant_id") or "").strip()
    if not tenant_id:
        return _outcome("failed", False, error="tenant_required", audit=audit)

    import httpx  # noqa: PLC0415
    from jonex_core.common.config import get_config  # noqa: PLC0415
    from jonex_core.common.sidecar_client import post_sidecar  # noqa: PLC0415

    cfg = get_config()
    base = (cfg.SIDECAR_URL or "http://sidecar:8000").rstrip("/")
    timeout = httpx.Timeout(connect=3.0, read=max(3.0, timeout_ms / 1000.0 + 5.0), write=10.0, pool=3.0)
    payload = {
        "capability_id": CODE_CAPABILITY_ID,
        "payload": {
            "action": "run_code",
            "data": {
                "language": code["language"], "source": code["source"],
                "arguments": arguments or {}, "timeout_ms": int(timeout_ms),
            },
        },
        "tenant_id": tenant_id,
    }
    try:
        async with httpx.AsyncClient(
            base_url=base, headers={"X-API-Key": cfg.GATEWAY_API_KEY}, timeout=timeout,
        ) as http:
            resp = await post_sidecar(http, payload, tenant_id)
    except httpx.TimeoutException:
        return _outcome("failed", False, error="timeout", audit=audit)
    except Exception:  # noqa: BLE001 — 沙箱不可达：按工具不可用回，不外呼
        return _outcome("tool_unavailable", False, error="code_runner_unavailable", audit=audit)

    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return _outcome("failed", False, error="bad_response", audit=audit)
    if not body.get("success"):
        details = body.get("details") or {}
        reason = details.get("reason") or str(body.get("message") or "failed").split(":", 1)[0].strip()
        return _outcome("failed", False, error=reason or "failed", audit=audit)
    data = body.get("data") or {}
    ok = bool(data.get("ok"))
    extra = {}
    for key in ("stdout", "stderr"):
        if data.get(key):
            extra[key] = str(data[key])[:2000]
    if data.get("message"):
        extra["message"] = str(data.get("message"))[:500]
    if ok:
        return _outcome("executed", True, output=data.get("output"), duration_ms=int(data.get("duration_ms") or 0),
                        audit=audit, extra=extra)
    return _outcome("failed", False, error=str(data.get("error") or "failed"),
                    duration_ms=int(data.get("duration_ms") or 0), audit=audit, extra=extra)


__all__ = [
    "CODE_CAPABILITY_ID", "LANGUAGES", "MAX_SOURCE_BYTES", "DEFAULT_TIMEOUT_MS", "MAX_TIMEOUT_MS",
    "validate_code_capability", "code_digest", "run_code",
]
