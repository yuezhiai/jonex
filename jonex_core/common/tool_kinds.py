"""按 kind 分发执行统一工具（设计 §7：executable 由 runner 派生）。

http / echo → jonex_core.common.tool_invocation.invoke_tool（现有）
model       → jonex_core.common.model_runtime.chat（直连用户端点，不计量）
vision / ocr → jonex_core.common.vision_runtime（内置档位，走 llm-gateway）

返回形状与 invoke_tool 一致：{status, ok, output?, error?, duration_ms}。
"""
from __future__ import annotations

import json
from typing import Any, Optional

from jonex_core.common.tool_invocation import (
    STATUS_EXECUTED,
    STATUS_FAILED,
    STATUS_NO_RUNTIME,
    invoke_tool,
)

HTTP_KINDS = ("http", "echo", "")
MODEL_KINDS = ("model",)
VISION_KINDS = ("vision", "ocr")
CODE_KINDS = ("code",)


def _failed(code: str, duration_ms: int = 0) -> dict:
    return {"status": STATUS_FAILED, "ok": False, "error": code, "duration_ms": duration_ms}


def _model_payload(arguments: dict) -> dict:
    args = arguments or {}
    if isinstance(args.get("messages"), list):
        return {"messages": args["messages"]}
    text = args.get("prompt") or args.get("text")
    if not isinstance(text, str):
        text = json.dumps(args, ensure_ascii=False) if args else ""
    return {"messages": [{"role": "user", "content": text}]}


def _vision_payload(arguments: dict) -> dict:
    args = arguments or {}
    return {"images": args.get("images") or [], "text_hint": args.get("text_hint")}


def _from_runtime_result(result: dict) -> dict:
    ok = result.get("status") == "succeeded"
    out: dict = {
        "status": STATUS_EXECUTED if ok else STATUS_FAILED,
        "ok": ok,
        "duration_ms": result.get("duration_ms") or 0,
    }
    if ok:
        out["output"] = {"text": result.get("text") or ""}
        if result.get("usage") is not None:
            out["usage"] = result["usage"]
    else:
        out["error"] = result.get("error_code") or "failed"
    if result.get("audit"):
        out["audit"] = result["audit"]
    return out


async def run_tool_by_kind(
    kind: Optional[str],
    capability: Optional[dict],
    runtime: Optional[dict],
    secret_encrypted: Optional[str],
    input_schema: Optional[dict],
    arguments: dict,
    context: Optional[dict] = None,
    *,
    timeout_cap: Optional[float] = None,
    max_output_chars: Optional[int] = None,
    model_runner: Optional[Any] = None,
    runner: Optional[Any] = None,
) -> dict:
    """按 kind 分发。http/echo 与既有 invoke_tool 完全一致（行为不变）。

    `model_runner`：vision/ocr 走 model_ref 时的解析执行回调（由持凭据/能跨服务的调用方注入）
    签名 async (messages, context) -> 与 invoke_tool 同形的 outcome。
    """
    k = (kind or "http").strip().lower()
    ctx = dict(context or {})
    if k in HTTP_KINDS:
        kwargs: dict = {"timeout_cap": timeout_cap}
        if max_output_chars is not None:
            kwargs["max_output_chars"] = max_output_chars
        if runner is not None:
            kwargs["runner"] = runner
        return await invoke_tool(runtime, secret_encrypted, input_schema, arguments or {}, ctx, **kwargs)
    if k in MODEL_KINDS:
        from jonex_core.common.crypto import decrypt_secret  # noqa: PLC0415
        from jonex_core.common.model_runtime import chat  # noqa: PLC0415

        cfg = ((capability or {}).get("model") or {})
        if not cfg:
            return _failed("no_model_config")
        try:
            plain = decrypt_secret(secret_encrypted) if secret_encrypted else None
        except Exception:  # noqa: BLE001
            return _failed("secret_unreadable")
        return _from_runtime_result(await chat(cfg, plain, _model_payload(arguments), context=ctx))
    if k in CODE_KINDS:
        from jonex_core.common import code_runtime  # noqa: PLC0415

        return await code_runtime.run_code(capability or {}, arguments or {}, ctx)
    if k in VISION_KINDS:
        from jonex_core.common import vision_runtime as vr  # noqa: PLC0415

        profile = (capability or {}).get("vision_profile")
        if not profile:
            ref = (capability or {}).get("model_ref")
            if not ref:
                return _failed("unknown_profile")
            if model_runner is None:
                return _failed("model_ref_not_wired")
            try:
                images = vr.validate_payload(_vision_payload(arguments))
            except Exception as exc:  # noqa: BLE001
                return _failed(getattr(exc, "details", {}).get("reason") or "bad_payload")
            prompt = (capability or {}).get("prompt") or (
                "识别图片中的全部文字，原样输出。" if k == "ocr" else "读取图片中的结构化信息，只输出 JSON。"
            )
            text_hint = (arguments or {}).get("text_hint")
            text = (str(text_hint) + "\n" + prompt).strip() if text_hint else prompt
            messages = [{
                "role": "user",
                "content": [{"type": "text", "text": text}]
                + [{"type": "image", "bytes": i["bytes"], "mime_type": i["mime_type"]} for i in images],
            }]
            return await model_runner(messages, ctx)
        fn = vr.run_vision if k == "vision" else vr.run_ocr
        return _from_runtime_result(await fn(profile, _vision_payload(arguments), context=ctx))
    return _failed("unknown_kind")


__all__ = ["run_tool_by_kind", "HTTP_KINDS", "MODEL_KINDS", "VISION_KINDS", "CODE_KINDS", "_from_runtime_result"]
