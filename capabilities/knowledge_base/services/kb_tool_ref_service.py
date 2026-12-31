"""Knowledge Base — KB 引用平台/租户工具（kb_tool_refs）服务。

设计 §4.4 / §6.2：
  · 引用只表达「允许用」+ 参数覆盖；**不带凭据**（v2.9 决定，无覆盖密钥）
  · params_override 在创建时只做**结构**校验（键名、条目上限、禁形状键）；
    白名单比对（input_schema）留到执行前（v2.14：避免创建引用依赖 catalog resolver）
"""
from __future__ import annotations

import re
import uuid
from typing import Any, Optional

from sqlalchemy.exc import IntegrityError

from jonex_core.common import get_db_session
from jonex_core.common.exceptions import InvalidParameterError, ResourceAlreadyExistsError
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant
from jonex_core.common.tool_ref import PROVIDER_BUSINESS_DOMAIN

from capabilities.knowledge_base.repository.kb_tool_ref_repository import KbToolRefRepository

MAX_OVERRIDE_ENTRIES = 50
_PARAM_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.\-]{0,127}$")
# 形状键：params_override 只能覆盖「参数值」，不能改请求形状或鉴权
SHAPE_KEYS = frozenset({"method", "url", "auth", "response", "headers", "path", "body"})


def validate_params_override(value: Any) -> dict:
    """结构校验（不看 input_schema —— 那是执行前的事）。"""
    if value in (None, "", {}):
        return {}
    if not isinstance(value, dict):
        raise InvalidParameterError(message=translate(
            "err.kb_tool_ref.invalid_params", fallback="params_override 必须是对象",
        ))
    if len(value) > MAX_OVERRIDE_ENTRIES:
        raise InvalidParameterError(message=translate(
            "err.kb_tool_ref.too_many_params",
            params={"max": MAX_OVERRIDE_ENTRIES},
            fallback=f"params_override 最多 {MAX_OVERRIDE_ENTRIES} 项",
        ))
    out: dict = {}
    for key, item in value.items():
        name = str(key)
        if name.lower() in SHAPE_KEYS:
            raise InvalidParameterError(message=translate(
                "err.kb_tool_ref.shape_key", params={"key": name},
                fallback=f"params_override 不能覆盖请求形状键：{name}",
            ))
        if not _PARAM_KEY_RE.match(name):
            raise InvalidParameterError(message=translate(
                "err.kb_tool_ref.bad_param_key", params={"key": name},
                fallback=f"参数名不合法：{name}",
            ))
        out[name] = item
    return out


class KbToolRefService:
    """KB 引用 CRUD（按 KB 作用域；权限在 capability 层按知识库写口径判定）。"""

    async def list(self, tenant_id: str, knowledge_base_id: str) -> dict:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            rows = await KbToolRefRepository(session).list_by_kb(tenant_id, knowledge_base_id)
            return {"items": [r.to_dict() for r in rows], "total": len(rows)}

    async def create(self, tenant_id: str, data: dict, user_id: Optional[str] = None) -> dict:
        tenant_id = require_tenant(tenant_id)
        kb_id = str(data.get("knowledge_base_id") or "").strip()
        tool_id = str(data.get("tool_id") or "").strip()
        provider = str(data.get("tool_provider") or PROVIDER_BUSINESS_DOMAIN).strip()
        if not kb_id or not tool_id:
            raise InvalidParameterError(message=translate(
                "err.kb_tool_ref.required", fallback="knowledge_base_id 与 tool_id 必填",
            ))
        if provider != PROVIDER_BUSINESS_DOMAIN:
            raise InvalidParameterError(message=translate(
                "err.kb_tool_ref.provider",
                fallback="kb_tool_refs 只引用 business_domain 的工具（KB 自有工具不需要引用）",
            ))
        params_override = validate_params_override(data.get("params_override"))
        enabled = bool(data.get("enabled", True))
        from .procedural_gate import require_kb_procedural_enabled  # noqa: PLC0415

        await require_kb_procedural_enabled(tenant_id, kb_id)
        # attach 时校验：工具存在、本租户可用（grant 启用）。用 resolver（含 tenant grant 校验）。
        # 失败码原样抛出（tool_not_found / grant_disabled / tenant_mismatch）；
        # Sidecar 不可达时不放行也不阻断——记 warning 后继续（调用期 bound resolver 仍会拦）。
        try:
            from . import bd_tool_client  # noqa: PLC0415
            from jonex_core.common.tool_resolve import ToolResolveError  # noqa: PLC0415

            await bd_tool_client.resolve_catalog_tool(tenant_id, tool_id)
        except ToolResolveError:
            raise
        except Exception as exc:  # noqa: BLE001 — 网络/配置类错误不阻断 attach
            import logging  # noqa: PLC0415

            logging.getLogger(__name__).warning("kb_tool_ref attach: 跳过 grant 校验(%s)", type(exc).__name__)

        async with get_db_session() as session:
            repo = KbToolRefRepository(session)
            if await repo.get_active(tenant_id, kb_id, tool_id):
                raise ResourceAlreadyExistsError(message=translate(
                    "err.kb_tool_ref.duplicate", fallback="该知识库已引用这个工具",
                ))
            try:
                obj = await repo.create(
                    id=uuid.uuid4().hex,
                    tenant_id=tenant_id,
                    knowledge_base_id=kb_id,
                    tool_provider=provider,
                    tool_id=tool_id,
                    params_override=params_override,
                    enabled=enabled,
                    created_by=user_id,
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raise ResourceAlreadyExistsError(message=translate(
                    "err.kb_tool_ref.duplicate", fallback="该知识库已引用这个工具",
                ))
            return obj.to_dict()

    async def update(
        self, tenant_id: str, ref_id: str, data: dict, user_id: Optional[str] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        kb_id = str(data.get("knowledge_base_id") or "").strip()
        from .procedural_gate import require_kb_procedural_enabled  # noqa: PLC0415

        await require_kb_procedural_enabled(tenant_id, kb_id)
        async with get_db_session() as session:
            repo = KbToolRefRepository(session)
            obj = await repo.get_required(tenant_id, kb_id, ref_id)
            if "params_override" in data:
                obj.params_override = validate_params_override(data.get("params_override"))
            if "enabled" in data:
                obj.enabled = bool(data.get("enabled"))
            await session.commit()
            return obj.to_dict()

    async def delete(self, tenant_id: str, ref_id: str, knowledge_base_id: str) -> bool:
        tenant_id = require_tenant(tenant_id)
        async with get_db_session() as session:
            repo = KbToolRefRepository(session)
            obj = await repo.get_required(tenant_id, knowledge_base_id, ref_id)
            obj.is_deleted = 1
            await session.commit()
            return True


__all__ = ["KbToolRefService", "validate_params_override", "SHAPE_KEYS", "MAX_OVERRIDE_ENTRIES"]
