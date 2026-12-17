"""内核：视觉/OCR 运行时（设计 §7.3）。

· 走 llm-gateway（内网固定地址）；gateway 地址 / internal token / model / scene
  全部由进程（代码 + 部署配置）拥有，工具行只能选一个 `vision_profile` 档位名
· 只收图片（png/jpeg/webp）；PDF → unsupported_mime（v2.11 决定）
· 与 model_runtime 共用服务端硬上限（配置只能收紧）
"""
from __future__ import annotations

import os
import time
from typing import Any, Optional

from jonex_core.common import model_runtime as _mr
from jonex_core.common.exceptions import InvalidParameterError


class VisionProfile(dict):
    """服务端白名单里的视觉档位（代码内注册，数据库不可写）。"""


# 档位注册表：scene / model / max_tokens 都由进程决定
VISION_PROFILES: dict[str, dict] = {
    "review.label_reader": {
        "kind": "vision",
        "scene": "logic_fact_extract",
        "model": os.getenv("VISION_RUNTIME_MODEL", "deepseek-v4-flash-202605"),
        "prompt": "读取图片中的结构化信息，只输出 JSON。",
        "max_tokens": 2048,
    },
    "review.ocr": {
        "kind": "ocr",
        "scene": "logic_fact_extract",
        "model": os.getenv("VISION_RUNTIME_MODEL", "deepseek-v4-flash-202605"),
        "prompt": "识别图片中的全部文字，原样输出。",
        "max_tokens": 2048,
    },
}


def _gateway_host() -> str:
    return (
        os.getenv("LLM_GATEWAY_URL")
        or os.getenv("ONTOLOGY_LLM_BINDING_HOST")
        or "http://llm-gateway:8787/v1"
    ).rstrip("/")


def _gateway_token() -> str:
    return (
        os.getenv("ONTOLOGY_LLM_BINDING_API_KEY")
        or (os.getenv("LLMGW_INTERNAL_TOKENS") or "").split(",")[0].strip()
    )


def make_ping_png(size: int = 8) -> bytes:
    """造一张最小的纯色 PNG，用于 vision/ocr 连通性测试（不依赖外部资源）。"""
    import struct  # noqa: PLC0415
    import zlib  # noqa: PLC0415

    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\x80\x80\x80" * size for _ in range(size))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def validate_profile(profile: Any, kind: str = "vision") -> dict:
    if not isinstance(profile, str) or profile not in VISION_PROFILES:
        raise InvalidParameterError(
            message=f"未知的 {kind} 档位: {profile}",
            details={"reason": "unknown_profile"},
        )
    spec = dict(VISION_PROFILES[profile])
    if kind == "ocr" and spec.get("kind") not in ("ocr", "vision"):
        raise InvalidParameterError(message="档位类型不匹配", details={"reason": "kind_mismatch"})
    return spec


def validate_payload(payload: Any) -> list[dict]:
    """校验 images：只收图片（拒绝 PDF 等），返回规范化后的 image list。"""
    if not isinstance(payload, dict):
        raise InvalidParameterError(message="payload 必须是对象", details={"reason": "bad_payload"})
    images = payload.get("images") or []
    if not isinstance(images, list) or len(images) > _mr.MAX_IMAGES:
        raise InvalidParameterError(message="images 数量超限", details={"reason": "bad_payload"})
    out = []
    for item in images:
        if not isinstance(item, dict):
            raise InvalidParameterError(message="images 项必须是对象", details={"reason": "bad_payload"})
        mime = str(item.get("mime_type") or "").strip().lower()
        if mime == "application/pdf":
            raise InvalidParameterError(
                message="PDF 不进 vision_runtime（走上传链 MinerU 解析）",
                details={"reason": "unsupported_mime"},
            )
        if mime not in _mr.ALLOWED_IMAGE_MIME:
            raise InvalidParameterError(
                message=f"不支持的图片类型: {mime}",
                details={"reason": "unsupported_mime"},
            )
        raw = item.get("bytes") or b""
        if not isinstance(raw, (bytes, bytearray)) or not raw:
            raise InvalidParameterError(message="images.bytes 必须是非空字节", details={"reason": "bad_payload"})
        if len(raw) > _mr.MAX_IMAGE_BYTES:
            raise InvalidParameterError(message="单张图片超过解码上限", details={"reason": "bad_payload"})
        out.append({"bytes": bytes(raw), "mime_type": mime})
    return out


async def _call(
    profile: str, kind: str, payload: dict, *, context: Optional[dict],
) -> dict:
    started = time.perf_counter()
    audit: dict = {}
    try:
        spec = validate_profile(profile, kind)
        images = validate_payload(payload)
        text_hint = str((payload or {}).get("text_hint") or "")
        prompt = (text_hint + "\n" + spec["prompt"]).strip() if text_hint else spec["prompt"]
        messages = [{
            "role": "user",
            "content": [{"type": "text", "text": prompt}]
            + [{"type": "image", "bytes": img["bytes"], "mime_type": img["mime_type"]} for img in images],
        }]
        config = {
            "protocol": "openai",
            "base_url": _gateway_host(),
            "model": spec["model"],
            "auth": {"type": "bearer"},
            "params": {"max_tokens": spec.get("max_tokens")},
            "limits": {},
        }
        body, _stats = _mr.build_request_body(config, {"messages": messages})
        audit = _mr.audit_summary(config, _stats)
    except InvalidParameterError as exc:
        return {
            "status": "failed", "text": "",
            "error_code": (exc.details or {}).get("reason") or "bad_payload",
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "audit": _mr.audit_summary({"base_url": _gateway_host()}, {}),
        }
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {_gateway_token()}",
        "X-Jonex-Scene": spec["scene"],
    }
    ctx = context or {}
    if ctx.get("tenant_id"):
        headers["X-Jonex-Tenant-Id"] = str(ctx["tenant_id"])
    if ctx.get("knowledge_base_id"):
        headers["X-Jonex-Kb-Id"] = str(ctx["knowledge_base_id"])
    if ctx.get("user_id"):
        headers["X-Jonex-User-Id"] = str(ctx["user_id"])
    url = _gateway_host() + "/chat/completions"
    try:
        status_code, raw = await _mr._post_json(url, headers, body, float(_mr.MAX_TIMEOUT_SECONDS))
    except Exception as exc:  # noqa: BLE001
        return {"status": "failed", "text": "", "error_code": "transport_error",
                "error": type(exc).__name__,
                "duration_ms": int((time.perf_counter() - started) * 1000), "audit": audit}
    duration_ms = int((time.perf_counter() - started) * 1000)
    if status_code >= 400 or not raw:
        return {"status": "failed", "text": "", "error_code": f"http_{status_code}",
                "duration_ms": duration_ms, "audit": audit}
    if len(raw) > _mr.MAX_RESPONSE_BYTES:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "duration_ms": duration_ms, "audit": audit}
    try:
        import json  # noqa: PLC0415

        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "duration_ms": duration_ms, "audit": audit}
    text = _mr._extract_text("openai", data)
    if text is None:
        return {"status": "failed", "text": "", "error_code": "bad_response",
                "duration_ms": duration_ms, "audit": audit}
    return {"status": "succeeded", "text": text, "duration_ms": duration_ms, "audit": audit}


async def run_vision(profile: str, payload: dict, *, context: Optional[dict] = None) -> dict:
    return await _call(profile, "vision", payload, context=context)


async def run_ocr(profile: str, payload: dict, *, context: Optional[dict] = None) -> dict:
    return await _call(profile, "ocr", payload, context=context)


__all__ = ["VISION_PROFILES", "validate_profile", "validate_payload", "run_vision", "run_ocr", "make_ping_png"]
