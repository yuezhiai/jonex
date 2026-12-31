# -*- coding:utf-8 -*-
"""把 jonex 侧 TBox 同步到 Ontology Builder。

- 环境配置了 Ontology Builder（`ONTOLOGY_BUILDER_BASE_URL` / `NEXONTO_BASE_URL`
  且配置了 `KB_REFRESH_AUTH_SECRET`）时，调用 OB 的 `POST /api/kb-refresh/sync`；
- 未配置或 OB 不可达时跳过同步，不阻塞本地保存/导入/更新。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

from jonex_core.common.exceptions import JonexException, ServiceUnavailableError
from jonex_core.common.tenant import require_tenant

from .model_update import HttpxTransport, JsonTransport, sign_kb_refresh_token

logger = logging.getLogger(__name__)

DEFAULT_ONTOLOGY_BUILDER_SYNC_TIMEOUT = 5.0


def resolve_ontology_builder_base_url(explicit: Optional[str] = None) -> str:
    if explicit is not None:
        return explicit.strip().rstrip("/")
    for env_name in ("ONTOLOGY_BUILDER_BASE_URL", "NEXONTO_BASE_URL"):
        value = (os.getenv(env_name) or "").strip()
        if value:
            return value.rstrip("/")
    return ""


def resolve_kb_refresh_secret(explicit: Optional[str] = None) -> str:
    if explicit is not None:
        return explicit.strip()
    return (os.getenv("KB_REFRESH_AUTH_SECRET") or "").strip()


class OntologyBuilderSyncService:
    """Ontology Builder TBox 同步客户端（best-effort）。"""

    def __init__(
        self,
        *,
        compiler: Any = None,
        knowledge_infos: Any = None,
        transport: Optional[JsonTransport] = None,
        base_url: Optional[str] = None,
        secret: Optional[str] = None,
        timeout: float = DEFAULT_ONTOLOGY_BUILDER_SYNC_TIMEOUT,
    ) -> None:
        self.compiler = compiler
        self.knowledge_infos = knowledge_infos
        self.transport = transport or HttpxTransport(timeout=timeout)
        self._explicit_base_url = base_url
        self._explicit_secret = secret
        self.timeout = timeout

    def is_configured(self) -> bool:
        return bool(
            resolve_ontology_builder_base_url(self._explicit_base_url)
            and resolve_kb_refresh_secret(self._explicit_secret)
        )

    async def _export_schema_yaml(
        self, compiler: Any, tenant_id: str, knowledge_base_id: str,
    ) -> dict[str, Any]:
        """导出待同步的 TBox YAML。

        v3 release 包优先；无法产出时回退 legacy v1，但**不静默** —— 回退原因与
        「可能丢失 axioms/classification/mappings」的告警随返回值回传给调用方。
        """
        warnings: list[str] = []
        fallback_reason: Optional[str] = None
        v3_result: Any = None
        try:
            v3_result = await compiler.export_compiled_schema_yaml(
                knowledge_base_id, tenant_id, profile="release", format_version=3,
            )
        except Exception as exc:  # noqa: BLE001 — v3 导出不可用时回退 legacy（但必须可见）
            fallback_reason = "v3_export_error"
            warnings.append(
                f"v3 交换包导出失败（{exc}），已回退 legacy v1 YAML —— "
                "同步内容可能丢失 axioms/classification/mappings 与 relation_cardinality 约束"
            )
        if isinstance(v3_result, dict) and v3_result.get("yaml_text"):
            v3_warnings = v3_result.get("warnings") or []
            return {
                "yaml_text": str(v3_result["yaml_text"]),
                "warnings": [str(item) for item in v3_warnings],
                "fallback_reason": None,
                "identity_migration_required": False,
            }
        if fallback_reason is None:
            missing = (
                list(v3_result.get("missing_identity") or [])
                if isinstance(v3_result, dict) else []
            )
            if isinstance(v3_result, dict) and (
                v3_result.get("identity_migration_required") or missing
            ):
                fallback_reason = "identity_migration_required"
                warnings.append(
                    "v3 交换包导出被跳过"
                    f"（identity_migration_required：{len(missing)} 个条目缺少稳定身份），"
                    "已回退 legacy v1 YAML —— 同步内容可能丢失 "
                    "axioms/classification/mappings 与 relation_cardinality 约束"
                )
            else:
                fallback_reason = "v3_export_empty"
                warnings.append(
                    "v3 交换包导出未产出 yaml_text，已回退 legacy v1 YAML —— "
                    "同步内容可能丢失 axioms/classification/mappings 与 relation_cardinality 约束"
                )
        # 缺少稳定身份（identity_migration_required）等情况回退 legacy YAML，
        # 与更新模型的种子导出保持一致，保证现有知识库仍能同步。
        legacy = await compiler.export_compiled_schema_yaml(
            knowledge_base_id, tenant_id, profile=None, format_version=1,
        )
        legacy_warnings = legacy.get("warnings") if isinstance(legacy, dict) else None
        if legacy_warnings:
            warnings.extend(str(item) for item in legacy_warnings)
        return {
            "yaml_text": str((legacy or {}).get("yaml_text") or "") if isinstance(legacy, dict) else "",
            "warnings": warnings,
            "fallback_reason": fallback_reason,
            "identity_migration_required": fallback_reason == "identity_migration_required",
        }

    async def _kb_name(self, tenant_id: str, knowledge_base_id: str) -> str:
        if self.knowledge_infos is None:
            return ""
        try:
            kb = await self.knowledge_infos.get(knowledge_base_id, tenant_id)
        except Exception:  # noqa: BLE001 — KB 名称只作展示，取不到不影响同步
            return ""
        if isinstance(kb, dict):
            return str(kb.get("name") or "")
        return str(getattr(kb, "name", "") or "")

    async def sync_compiled_schema(
        self,
        tenant_id: str,
        knowledge_base_id: str,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)
        base_url = resolve_ontology_builder_base_url(self._explicit_base_url)
        secret = resolve_kb_refresh_secret(self._explicit_secret)
        if not base_url or not secret:
            return {"status": "skipped", "reason": "not_configured"}

        if self.compiler is None:
            from .ontology_compiler import OntologyCompiler

            compiler = OntologyCompiler()
        else:
            compiler = self.compiler

        try:
            exported = await self._export_schema_yaml(
                compiler, tenant_id, knowledge_base_id,
            )
        except Exception as exc:  # noqa: BLE001
            return {"status": "skipped", "reason": "schema_unavailable", "detail": str(exc)}
        yaml_text = str(exported.get("yaml_text") or "")
        export_warnings = list(exported.get("warnings") or [])
        fallback_reason = exported.get("fallback_reason")

        def _with_export_meta(result: dict) -> dict:
            result["warnings"] = list(export_warnings)
            if fallback_reason is not None:
                result["fallback_reason"] = fallback_reason
            if exported.get("identity_migration_required"):
                result["identity_migration_required"] = True
            return result

        if not yaml_text.strip():
            return _with_export_meta({"status": "skipped", "reason": "schema_unavailable"})

        kb_name = await self._kb_name(tenant_id, knowledge_base_id)
        payload = {
            "kbId": knowledge_base_id,
            "kbName": kb_name or knowledge_base_id,
            "schemaYaml": yaml_text,
        }
        headers = {"X-KB-Refresh-Token": sign_kb_refresh_token(tenant_id, secret)}
        try:
            response = await self.transport.post_json(
                f"{base_url}/api/kb-refresh/sync", payload, headers=headers,
            )
        except ServiceUnavailableError as exc:
            # 连接失败/超时：视为环境不存在 Ontology Builder，跳过同步
            logger.info(
                "Ontology Builder 不可达，跳过 TBox 同步 kb=%s: %s",
                knowledge_base_id, exc,
            )
            return _with_export_meta({
                "status": "skipped", "reason": "unreachable", "detail": str(exc),
            })
        except JonexException as exc:
            return _with_export_meta({"status": "failed", "detail": str(exc)})
        except Exception as exc:  # noqa: BLE001
            return _with_export_meta({"status": "failed", "detail": str(exc)})
        return _with_export_meta({"status": "synced", "response": response})
