"""内核：用户自建模型端点直连（设计 §7.4）。

· 直连用户声明的 base_url，**不经 llm-gateway、不计量**
· 凭据由调用方解密后传入（本模块不读库、不存凭据）
· 服务端硬上限不可被工具配置放大（limits 只能收紧）
· 凭据类调用强制 HTTPS（无例外）；headers 里不许写 Authorization/Cookie
"""
from __future__ import annotations

import base64
import json
import time
from typing import Any, Optional
from urllib.parse import urlparse, urlencode

from jonex_core.common.exceptions import InvalidParameterError

# ── 服务端硬上限（不接受任何工具配置覆盖）──
MAX_MESSAGES = 32
MAX_TEXT_BYTES = 256 * 1024
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 8 * 1024 * 1024            # 单张解码后
MAX_ENCODED_IMAGE_BYTES = 24 * 1024 * 1024   # base64 编码后合计
MAX_REQUEST_BYTES = 32 * 1024 * 1024         # 最终请求体
MAX_RESPONSE_BYTES = 1 * 1024 * 1024
MAX_TIMEOUT_SECONDS = 60
MAX_RETRY_ATTEMPTS = 1

PROTOCOLS = ("openai", "anthropic", "vllm-compat")
AUTH_TYPES = ("none", "bearer", "api_key_header", "api_key_query", "basic")
ALLOWED_IMAGE_MIME = ("image/png", "image/jpeg", "image/webp")

# 可配置项 → 服务端硬上限
_LIMIT_CAPS = {
    "max_messages": MAX_MESSAGES,
    "max_text_bytes": MAX_TEXT_BYTES,
    "max_images": MAX_IMAGES,
    "max_image_bytes": MAX_IMAGE_BYTES,
    "max_encoded_image_bytes": MAX_ENCODED_IMAGE_BYTES,
    "max_request_bytes": MAX_REQUEST_BYTES,
    "max_response_bytes": MAX_RESPONSE_BYTES,
    "timeout_seconds": MAX_TIMEOUT_SECONDS,
    "retry_attempts": MAX_RETRY_ATTEMPTS,
}


def _bad(message: str, code: str = "invalid_config", **details) -> InvalidParameterError:
    return InvalidParameterError(message=message, details={"reason": code, **details})


def effective_limits(config: Optional[dict] = None) -> dict:
    """配置值 ∩ 硬上限（取 min）。"""
    cfg = config or {}
    limits = cfg.get("limits") or {}
    out = {}
    for key, cap in _LIMIT_CAPS.items():
        raw = limits.get(key, cap)
        if raw is None:
            raw = cap
        if not isinstance(raw, (int, float)) or isinstance(raw, bool) or raw <= 0:
            raise _bad(f"limits.{key} 必须是正数", "invalid_limit", field=key)
        out[key] = min(raw, cap)
    return out


def validate_model_config(config: Any) -> dict:
    """保存时校验 ModelConfig v1；返回规范化后的副本。"""
    if not isinstance(config, dict):
        raise _bad("model 配置必须是对象")
    cfg = dict(config)
    protocol = str(cfg.get("protocol") or "openai").strip().lower()
    if protocol not in PROTOCOLS:
        raise _bad(f"protocol 只能是 {'/'.join(PROTOCOLS)}", "invalid_protocol")
    cfg["protocol"] = protocol
    base_url = str(cfg.get("base_url") or "").strip()
    if not base_url:
        raise _bad("base_url 必填", "invalid_base_url")
    parsed = urlparse(base_url)
    if parsed.username or parsed.password:
        raise _bad("base_url 不能内嵌 userinfo", "invalid_base_url")
    if parsed.scheme not in ("http", "https"):
        raise _bad("base_url 只允许 http/https", "invalid_base_url")
    if not cfg.get("model"):
        raise _bad("model 必填", "invalid_model")
    auth = cfg.get("auth") or {"type": "none"}
    if not isinstance(auth, dict):
        raise _bad("auth 必须是对象")
    auth_type = str(auth.get("type") or "none").strip().lower()
    if auth_type not in AUTH_TYPES:
        raise _bad(f"auth.type 只能是 {'/'.join(AUTH_TYPES)}", "invalid_auth")
    # 凭据类调用强制 HTTPS（设计 §7.4：无例外；白名单不豁免 TLS）
    if auth_type != "none" and parsed.scheme != "https":
        raise _bad("带凭据的 model 端点必须使用 https", "tls_required")
    if auth_type == "basic" and not auth.get("username"):
        raise _bad("basic 鉴权必须提供 username", "invalid_auth")
    cfg["auth"] = {**auth, "type": auth_type}
    # limits 只能收紧：显式大于硬上限 → 拒绝（不是静默截断）
    limits = cfg.get("limits") or {}
    if not isinstance(limits, dict):
        raise _bad("limits 必须是对象")
    for key, value in limits.items():
        if key not in _LIMIT_CAPS:
            raise _bad(f"未知 limits 字段: {key}", "invalid_limit", field=key)
        if not isinstance(value, (int, float)) or isinstance(value, bool) or value <= 0:
            raise _bad(f"limits.{key} 必须是正数", "invalid_limit", field=key)
        if key == "retry_attempts":
            value = value
        cap = _LIMIT_CAPS[key]
        if value > cap:
            raise _bad(f"limits.{key}={value} 超过系统上限 {cap}", "limit_exceeds_system_max", field=key)
    cfg["limits"] = effective_limits(cfg)
    retry = cfg.get("retry") or {}
    attempts = retry.get("attempts", 0)
    if not isinstance(attempts, int) or attempts < 0 or attempts > MAX_RETRY_ATTEMPTS:
        raise _bad(f"retry.attempts 只能是 0..{MAX_RETRY_ATTEMPTS}", "invalid_retry")
    cfg["retry"] = {"attempts": attempts, "backoff_ms": int(retry.get("backoff_ms") or 0)}
    return cfg


def _encode_images(payload: dict, protocol: str, limits: dict) -> dict:
    """把统一 ContentPart（image: bytes+mime）编码成各协议形状，并校验分层限额。"""
    messages = list(payload.get("messages") or [])
    if len(messages) > limits["max_messages"]:
        raise _bad(f"messages 数量超过上限 {limits['max_messages']}", "bad_payload")
    text_bytes = 0
    encoded_bytes = 0
    images = 0
    mime_counts: dict = {}
    out_messages = []
    for msg in messages:
        content = msg.get("content")
        if isinstance(content, str):
            text_bytes += len(content.encode("utf-8"))
            out_messages.append({"role": msg.get("role", "user"), "content": content})
            continue
        parts = []
        for part in content or []:
            ptype = part.get("type")
            if ptype == "text":
                text = str(part.get("text") or "")
                text_bytes += len(text.encode("utf-8"))
                parts.append({"type": "text", "text": text})
            elif ptype == "image":
                raw = part.get("bytes") or b""
                mime = str(part.get("mime_type") or "")
                if mime not in ALLOWED_IMAGE_MIME:
                    raise _bad(f"不支持的图片类型: {mime}", "unsupported_mime")
                images += 1
                mime_counts[mime] = mime_counts.get(mime, 0) + 1
                if images > limits["max_images"]:
                    raise _bad(f"图片数量超过上限 {limits['max_images']}", "bad_payload")
                if len(raw) > limits["max_image_bytes"]:
                    raise _bad("单张图片超过解码上限", "bad_payload")
                b64 = base64.b64encode(raw).decode("ascii")
                encoded_bytes += len(b64)
                if encoded_bytes > limits["max_encoded_image_bytes"]:
                    raise _bad("图片编码后合计超过上限", "bad_payload")
                if protocol == "anthropic":
                    parts.append({"type": "image", "source": {
                        "type": "base64", "media_type": mime, "data": b64}})
                else:
                    parts.append({"type": "image_url", "image_url": {
                        "url": f"data:{mime};base64,{b64}"}})
            else:
                raise _bad(f"不支持的 content 类型: {ptype}", "bad_payload")
        out_messages.append({"role": msg.get("role", "user"), "content": parts})
    if text_bytes > limits["max_text_bytes"]:
        raise _bad("文本合计超过上限", "bad_payload")
    return {"messages": out_messages, "image_count": images, "mime_counts": mime_counts}


def build_request_body(config: dict, payload: dict) -> tuple[dict, dict]:
    """组装请求体并做「最终请求体 ≤ 硬上限」校验。返回 (body, stats)。"""
    limits = effective_limits(config)
    protocol = str(config.get("protocol") or "openai")
    encoded = _encode_images(payload, protocol, limits)
    params = config.get("params") or {}
    body: dict = {"model": config.get("model"), "messages": encoded["messages"]}
    for k in ("temperature", "max_tokens", "top_p"):
        if params.get(k) is not None:
            body[k] = params[k]
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(raw) > limits["max_request_bytes"]:
        raise _bad("最终请求体超过上限", "bad_payload")
    return body, {
        "request_bytes": len(raw),
        "image_count": encoded.get("image_count", 0),
        "mime_counts": encoded.get("mime_counts", {}),
    }


def _auth_headers(config: dict, secret: Optional[str]) -> tuple[dict, dict]:
    auth = config.get("auth") or {}
    auth_type = str(auth.get("type") or "none")
    headers: dict = {"Content-Type": "application/json"}
    query: dict = {}
    if auth_type == "none" or not secret:
        return headers, query
    if auth_type == "bearer":
        headers["Authorization"] = f"Bearer {secret}"
    elif auth_type == "api_key_header":
        headers[str(auth.get("header_name") or "X-API-Key")] = secret
    elif auth_type == "api_key_query":
        query[str(auth.get("query_name") or "api_key")] = secret
    elif auth_type == "basic":
        raw = f"{auth.get('username') or ''}:{secret}".encode("utf-8")
        headers["Authorization"] = "Basic " + base64.b64encode(raw).decode("ascii")
    return headers, query


def _host_of(url: str) -> str:
    # 审计用的目标 host（只留 host，不带路径/查询/凭据）
    from urllib.parse import urlparse  # noqa: PLC0415

    try:
        return (urlparse(str(url or "")).hostname or "")[:255]
    except Exception:  # noqa: BLE001
        return ""


def audit_summary(cfg: dict, stats: dict) -> dict:
    # 最小审计摘要：目标 host、请求字节数、图片数与 MIME 计数（不含内容/凭据/请求头）
    return {
        "host": _host_of(str((cfg or {}).get("base_url") or "")),
        "request_bytes": int((stats or {}).get("request_bytes") or 0),
        "image_count": int((stats or {}).get("image_count") or 0),
        "mime_counts": dict((stats or {}).get("mime_counts") or {}),
    }


async def _post_json(url: str, headers: dict, body: dict, timeout: float) -> tuple[int, bytes]:
    import httpx  # noqa: PLC0415

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
        resp = await client.post(url, headers=headers, json=body)
        return resp.status_code, resp.content


def _extract_text(protocol: str, data: Any) -> Optional[str]:
    if not isinstance(data, dict):
        return None
    if protocol == "anthropic":
        blocks = data.get("content") or []
        texts = [b.get("text") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
        return "".join(t for t in texts if t) if texts else None
    choices = data.get("choices") or []
    if not choices:
        return None
    msg = (choices[0] or {}).get("message") or {}
    content = msg.get("content")
    return content if isinstance(content, str) else None


async def chat(
    config: dict, secret: Optional[str], payload: dict, *, context: Optional[dict] = None,
) -> dict:
    """直连模型端点（不经网关）；返回 {status, text, usage?, error_code?, duration_ms}。"""
    started = time.perf_counter()
    audit: dict = {}
    try:
        cfg = validate_model_config(config)
        body, _stats = build_request_body(cfg, payload or {})
        audit = audit_summary(cfg, _stats)
    except InvalidParameterError as exc:
        base_url = config.get("base_url") if isinstance(config, dict) else ""
        return {
            "status": "failed", "text": "", "error_code": (exc.details or {}).get("reason") or "bad_payload",
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "audit": audit_summary({"base_url": base_url}, {}),
        }
    limits = cfg["limits"]
    headers, query = _auth_headers(cfg, secret)
    url = str(cfg["base_url"]).rstrip("/") + "/chat/completions"
    if query:
        url = url + "?" + urlencode(query)
    attempts = int((cfg.get("retry") or {}).get("attempts") or 0)
    status_code = 0
    raw = b""
    last_err = ""
    for _ in range(attempts + 1):
        try:
            status_code, raw = await _post_json(url, headers, body, float(limits["timeout_seconds"]))
            last_err = ""
        except Exception as exc:  # noqa: BLE001
            last_err = type(exc).__name__
            status_code, raw = 0, b""
            continue
        if status_code < 500:
            break
    duration_ms = int((time.perf_counter() - started) * 1000)
    if last_err:
        return {"status": "failed", "text": "", "error_code": "transport_error",
                "error": last_err, "duration_ms": duration_ms, "audit": audit}
    truncated = len(raw) > limits["max_response_bytes"]
    if truncated:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "error": "response too large", "duration_ms": duration_ms, "audit": audit}
    if status_code >= 400:
        return {"status": "failed", "text": "", "error_code": f"http_{status_code}",
                "duration_ms": duration_ms, "audit": audit}
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "duration_ms": duration_ms, "audit": audit}
    text = _extract_text(str(cfg.get("protocol") or "openai"), data)
    if text is None:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "raw": raw[:2048].decode("utf-8", errors="replace"), "duration_ms": duration_ms, "audit": audit}
    out: dict = {"status": "succeeded", "text": text, "duration_ms": duration_ms, "audit": audit}
    usage = data.get("usage")
    if isinstance(usage, dict):
        out["usage"] = usage
    return out


def validate_tool_capability(kind: str, capability: Any) -> dict:
    """按 kind 校验 capability（保存期）：model → ModelConfig v1；vision/ocr → profile 或 model_ref。

    model_ref 只允许出现在 scope=kb 的 KB 自有工具（v2.13 方案 A）。
    """
    if not isinstance(capability, dict):
        raise _bad("capability 必须是对象")
    cap = dict(capability or {})
    if kind == "code":
        from jonex_core.common.code_runtime import validate_code_capability  # noqa: PLC0415

        cap["code"] = validate_code_capability(cap)
        return cap
    if kind == "model":
        cap["model"] = validate_model_config(cap.get("model") or {})
        return cap
    if kind in ("vision", "ocr"):
        has_profile = bool(cap.get("vision_profile"))
        has_ref = bool(cap.get("model_ref"))
        if has_profile == has_ref:
            raise _bad("vision/ocr 必须在 vision_profile 与 model_ref 中二选一", "invalid_capability")
        if has_ref:
            ref = cap.get("model_ref") or {}
            if not isinstance(ref, dict) or not ref.get("tool_id") or ref.get("provider") not in (
                "business_domain", "knowledge_base",
            ):
                raise _bad("model_ref 需要 {provider, tool_id, reference_id?}", "invalid_capability")
            if ref["provider"] == "business_domain" and not ref.get("reference_id"):
                raise _bad("business_domain 的 model_ref 必须带 reference_id", "invalid_capability")
        return cap
    return cap


__all__ = [
    "validate_tool_capability", "audit_summary",
    "MAX_MESSAGES", "MAX_TEXT_BYTES", "MAX_IMAGES", "MAX_IMAGE_BYTES",
    "MAX_ENCODED_IMAGE_BYTES", "MAX_REQUEST_BYTES", "MAX_RESPONSE_BYTES",
    "MAX_TIMEOUT_SECONDS", "MAX_RETRY_ATTEMPTS", "PROTOCOLS", "AUTH_TYPES",
    "ALLOWED_IMAGE_MIME", "effective_limits", "validate_model_config",
    "build_request_body", "chat",
]
