"""KB 侧：vision/ocr 的 model_ref 形态执行（设计 §7.4「与 vision/ocr 的关系」）。

model_ref = {provider, tool_id, reference_id?}：
  knowledge_base → 本库 model 工具（凭据留 KB，本地解密后直连）
  business_domain → 经 Sidecar 调 business_domain.run_catalog_tool（凭据不出 business_domain）

先校验目标 kind=model 且 capability.model.capabilities.supports_vision=true，再调用。
"""
from __future__ import annotations

from typing import Any, Optional

from sqlalchemy import select

from jonex_core.common import get_db_session
from jonex_core.common.tool_invocation import STATUS_EXECUTED, STATUS_FAILED
from jonex_core.common.tool_ref import PROVIDER_BUSINESS_DOMAIN, PROVIDER_KNOWLEDGE_BASE

from capabilities.knowledge_base.models.kb_tool import KbTool


def _failed(code: str) -> dict:
    return {"status": STATUS_FAILED, "ok": False, "error": code, "duration_ms": 0}


def _supports_vision(capability: dict) -> bool:
    model = (capability or {}).get("model") or {}
    caps = model.get("capabilities") or {}
    return caps.get("supports_vision") is True


def _from_runtime_result(result: dict) -> dict:
    ok = result.get("status") == "succeeded"
    out: dict = {"status": STATUS_EXECUTED if ok else STATUS_FAILED, "ok": ok,
                "duration_ms": result.get("duration_ms") or 0}
    if ok:
        out["output"] = {"text": result.get("text") or ""}
    else:
        out["error"] = result.get("error_code") or "failed"
    return out


async def run_with_model_ref(
    tenant_id: str, kb_id: str, model_ref: dict, messages: list, context: Optional[dict] = None,
) -> dict:
    """按 model_ref 执行一次模型调用（messages 为统一 ContentPart 形态）。"""
    ref = model_ref or {}
    provider = str(ref.get("provider") or "").strip()
    tool_id = str(ref.get("tool_id") or "").strip()
    ctx = dict(context or {})
    if not tool_id:
        return _failed("invalid_capability")

    if provider == PROVIDER_KNOWLEDGE_BASE:
        async with get_db_session() as session:
            obj = (await session.execute(select(KbTool).where(
                KbTool.id == tool_id, KbTool.tenant_id == tenant_id,
                KbTool.knowledge_base_id == kb_id, KbTool.is_deleted == 0,
            ))).scalars().first()
        if obj is None:
            return _failed("tool_not_found")
        if not obj.enabled:
            return _failed("tool_disabled")
        if (obj.kind or "") != "model":
            return _failed("kind_mismatch")
        capability = dict(obj.capability_json or {})
        if not _supports_vision(capability):
            return _failed("unsupported_capability")
        from jonex_core.common.crypto import decrypt_secret  # noqa: PLC0415
        from jonex_core.common.model_runtime import chat  # noqa: PLC0415

        try:
            plain = decrypt_secret(obj.secret_encrypted) if obj.secret_encrypted else None
        except Exception:  # noqa: BLE001
            return _failed("secret_unreadable")
        cfg = capability.get("model") or {}
        return _from_runtime_result(await chat(cfg, plain, {"messages": messages}, context=ctx))

    if provider == PROVIDER_BUSINESS_DOMAIN:
        from . import bd_tool_client  # noqa: PLC0415

        try:
            resolved = await bd_tool_client.resolve_catalog_tool(tenant_id, tool_id)
        except Exception as exc:  # noqa: BLE001 — resoler 失败码原样带回
            reason = (getattr(exc, "details", None) or {}).get("reason") or "tool_unavailable"
            return _failed(reason)
        if resolved.get("kind") != "model":
            return _failed("kind_mismatch")
        capability = resolved.get("capability") or {}
        if not _supports_vision(capability):
            return _failed("unsupported_capability")
        try:
            return await bd_tool_client.run_catalog_tool(
                tenant_id, tool_id, {"messages": messages}, ctx,
            )
        except Exception as exc:  # noqa: BLE001
            reason = (getattr(exc, "details", None) or {}).get("reason") or "tool_unavailable"
            return _failed(reason)

    return _failed("invalid_capability")


class _RefError(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def _invalid(reason: str, message: str = "") -> Exception:
    from jonex_core.common.exceptions import InvalidParameterError  # noqa: PLC0415
    from jonex_core.common.i18n import translate  # noqa: PLC0415

    msg = message or translate(
        f"err.tool_registry.{reason}", fallback=reason,
    )
    return InvalidParameterError(message=msg, details={"reason": reason})


async def _default_kb_tool_loader(tenant_id: str, kb_id: str, tool_id: str):
    async with get_db_session() as session:
        return (await session.execute(select(KbTool).where(
            KbTool.id == tool_id, KbTool.tenant_id == tenant_id,
            KbTool.knowledge_base_id == kb_id, KbTool.is_deleted == 0,
        ))).scalars().first()


async def _default_ref_loader(tenant_id: str, kb_id: str, reference_id: str):
    from capabilities.knowledge_base.models.kb_tool_ref import KbToolRef  # noqa: PLC0415

    async with get_db_session() as session:
        return (await session.execute(select(KbToolRef).where(
            KbToolRef.id == reference_id, KbToolRef.tenant_id == tenant_id,
            KbToolRef.knowledge_base_id == kb_id, KbToolRef.is_deleted == 0,
        ))).scalars().first()


async def validate_model_ref_target(
    tenant_id: str, kb_id: str, model_ref: dict, *,
    kb_tool_loader=None, ref_loader=None, catalog_resolver=None,
) -> None:
    """保存期校验 model_ref 目标（设计 §12 负向 13）：必须 kind=model 且 supports_vision=true。

    目标不存在 / 非 model / 未声明 supports_vision / 引用缺失或停用 / 跨租户 → 保存失败
    （InvalidParameterError + details.reason）。网络不可达按 attach 校验口径 warn 放行。
    """
    import logging  # noqa: PLC0415

    logger = logging.getLogger(__name__)
    ref = model_ref or {}
    provider = str(ref.get("provider") or "").strip()
    tool_id = str(ref.get("tool_id") or "").strip()
    if not tool_id or provider not in (PROVIDER_KNOWLEDGE_BASE, PROVIDER_BUSINESS_DOMAIN):
        raise _invalid("invalid_capability")

    if provider == PROVIDER_KNOWLEDGE_BASE:
        loader = kb_tool_loader or _default_kb_tool_loader
        obj = await loader(tenant_id, kb_id, tool_id)
        if obj is None:
            raise _invalid("tool_not_found")
        if getattr(obj, "enabled", False) is not True:
            raise _invalid("tool_disabled")
        if (getattr(obj, "kind", "") or "") != "model":
            raise _invalid("kind_mismatch")
        if not _supports_vision(dict(getattr(obj, "capability_json", None) or {})):
            raise _invalid("unsupported_capability")
        return

    # business_domain：必须有引用、引用要匹配且启用，再经 Sidecar 解析目标
    reference_id = str(ref.get("reference_id") or "").strip()
    if not reference_id:
        raise _invalid("reference_missing")
    rloader = ref_loader or _default_ref_loader
    row = await rloader(tenant_id, kb_id, reference_id)
    if row is None:
        raise _invalid("reference_missing")
    if (getattr(row, "tool_provider", "") or "") != PROVIDER_BUSINESS_DOMAIN \
            or (getattr(row, "tool_id", "") or "") != tool_id:
        raise _invalid("reference_mismatch")
    if getattr(row, "enabled", True) is not True:
        raise _invalid("reference_disabled")

    resolver = catalog_resolver
    if resolver is None:
        from . import bd_tool_client  # noqa: PLC0415

        resolver = bd_tool_client.resolve_catalog_tool
    from jonex_core.common.tool_resolve import ToolResolveError  # noqa: PLC0415

    try:
        resolved = await resolver(tenant_id, tool_id)
    except ToolResolveError as exc:
        reason = str((exc.details or {}).get("reason") or "tool_unavailable")
        if reason in ("tool_not_found", "tool_disabled", "grant_disabled", "tenant_mismatch",
                      "reference_missing", "reference_mismatch", "reference_disabled"):
            raise _invalid(reason) from exc
        raise _invalid("tool_unavailable") from exc
    except Exception as exc:  # noqa: BLE001 — 网络/传输不可达：按 attach 口径 warn 放行
        logger.warning("model_ref 保存期校验：平台解析不可达，放行 tool_id=%s err=%s", tool_id, exc)
        return
    if not resolved or (resolved.get("kind") or "") != "model":
        raise _invalid("kind_mismatch")
    if not _supports_vision(resolved.get("capability") or {}):
        raise _invalid("unsupported_capability")


__all__ = ["run_with_model_ref", "validate_model_ref_target"]
