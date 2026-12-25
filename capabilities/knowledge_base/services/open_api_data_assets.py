"""开放 API 数据资产读取（空间作用域，仅租户级超管 Key）。

数据资产覆盖四种 ``kb_type`` 关联的数据源、表、列、指标与血缘：

* 数据源：来自各知识库的 ``knowledge_data_sources``，只输出白名单元数据，
  绝不返回配置、连接信息、密钥哈希或调度内部 ID；
* 表 / 列：合并本体数据资产子图、虚拟语义发布契约与结构化文件表格发布，
  只暴露公开表名、列契约与计数，不暴露平台物理表名或内部 schema；
* 指标：合并抽象 Schema 指标与指标提案，只输出定义与状态；
* 血缘：合并图边、血缘边表与虚拟语义 Join 契约，只输出端点与来源/新鲜度。

门禁：普通 Key 在任何资源查询之前 fail-closed 返回 403 ``SCOPE_DENIED``，
响应不携带资产存在性或数量；超管 Key 必须显式提供合法 ``space_id`` 且空间
属于本租户并处于可用状态。所有输出递归剔除凭据、连接串、密钥与内部字段。
"""
from __future__ import annotations

import hashlib
import logging
from datetime import date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy import func

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    PermissionDeniedError,
    ResourceNotFoundError,
    ServiceUnavailableError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant
from jonex_core.common.open_api_space_scope import (
    is_super_admin_context,
    validate_resource_id,
    validate_space_id,
)

from . import open_api_service as runtime
from .kb_type_service import get_kb_type

logger = logging.getLogger(__name__)

_OBJECT = "data_asset"
_LIST_OBJECT = "data_asset_list"
_SCHEMA_VERSION = "1.0"

#: 对外契约的静态 kind 枚举。
DATA_ASSET_KINDS: tuple[str, ...] = (
    "data_source",
    "table",
    "column",
    "metric",
    "lineage",
)

_DIRECTIONS = frozenset({"upstream", "downstream", "both"})

#: 递归剔除的敏感/内部字段（精确匹配或包含敏感子串）。
_SENSITIVE_KEYS = frozenset({
    "tenant_id",
    "config_json",
    "connection_id",
    "connection_name",
    "connection_string",
    "ingest_key",
    "ingest_key_hash",
    "ingest_url",
    "schedule_task_id",
    "access_method_id",
    "reader_role",
    "contract_meta",
    "source_catalog_hash",
    "semantic_schema",
    "password",
    "passwd",
    "secret",
    "secret_key",
    "access_key",
    "access_key_id",
    "access_key_secret",
    "api_key",
    "api_secret",
    "token",
    "private_key",
    "credential",
    "credentials",
    "storage_key",
    "object_key",
    "cos_key",
    "bucket",
    "file_path",
    "raw_url",
    "neo4j_id",
    "element_id",
    "internal_id",
    "prompt_schema",
    "last_sync_message",
})
_SENSITIVE_SUBSTRINGS = (
    "password",
    "secret",
    "credential",
    "private_key",
    "api_key",
    "access_key",
    "connection_string",
    "ingest_key",
    "reader_role",
)

_PUBLIC_DATA_SOURCE_KEYS = frozenset({
    "name", "access_type", "source_origin", "sync_mode", "status",
    "last_sync_at", "last_sync_status", "document_count", "has_schema",
    "virtual_active", "created_at", "updated_at",
})

_PUBLIC_COLUMN_KEYS = frozenset({
    "name", "display_name", "type", "unit", "role", "description",
    "nullable", "is_pk", "primary_key", "precision", "dimension",
    "semantic_type", "index",
})

_PUBLIC_METRIC_KEYS = frozenset({
    "name", "display_name", "description", "formula", "formula_sql",
    "grain", "filters", "dimensions", "unit", "data_source_id",
    "source_tables", "aliases", "synonyms", "status", "rationale",
    "confidence", "usage", "decision_note",
})

_PUBLIC_LINEAGE_KEYS = frozenset({
    "from_table", "from_column", "to_table", "to_column", "origin",
    "note", "confidence", "last_seen_at", "stale", "data_source_id",
})


def _err(key: str, fallback: str, **params: Any) -> str:
    return translate(key, params=params or None, fallback=fallback)


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    return runtime._clamp_int(value, default=default, low=low, high=high)


def _iso(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _is_sensitive_key(key: str) -> bool:
    lowered = str(key).lower()
    if lowered in _SENSITIVE_KEYS:
        return True
    return any(marker in lowered for marker in _SENSITIVE_SUBSTRINGS)


def _redact(value: Any) -> Any:
    """递归剔除敏感键；纯值列表与原始值原样返回。"""
    if isinstance(value, dict):
        return {
            key: _redact(item)
            for key, item in value.items()
            if not _is_sensitive_key(str(key))
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, tuple):
        return [_redact(item) for item in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return value


def _project(item: Any, whitelist: frozenset[str]) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {}
    out: dict[str, Any] = {}
    for key in whitelist:
        if key in item and item[key] is not None:
            out[key] = _iso(item[key])
    return _redact(out)


def _normalize_columns(raw_columns: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_columns, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_columns):
        if not isinstance(raw, dict):
            continue
        projected = _project(raw, _PUBLIC_COLUMN_KEYS)
        name = str(projected.get("name") or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        projected["name"] = name
        projected.setdefault("index", index)
        out.append(projected)
    return out


def _asset_id(prefix: str, *parts: str) -> str:
    raw = "\x1f".join(str(part or "") for part in parts)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _require_super_admin(request: CapabilityRequest, action: str) -> tuple[str, dict[str, Any]]:
    """仅超管 Key 可调用；普通 Key 在查库前稳定 403，不泄露任何资源信息。"""
    tenant_id = require_tenant(request.tenant_id)
    context = runtime._require_context(request)
    if not is_super_admin_context(context):
        raise PermissionDeniedError(
            message=_err(
                "err.open_api.data_assets_super_only",
                "该开放 API Key 无权调用数据资产接口",
            ),
            details={"reason": "tenant_admin_required", "action": action},
        )
    return tenant_id, context


async def _resolve_space_scope(
    request: CapabilityRequest, data: dict[str, Any], action: str
) -> tuple[str, str]:
    tenant_id, _context = _require_super_admin(request, action)
    raw_space = data.get("space_id")
    if not isinstance(raw_space, str) or not raw_space.strip():
        raise InvalidParameterError(
            message=_err("err.open_api.context_missing", "缺少空间标识 space_id"),
            details={"field": "space_id", "reason": "space_required"},
        )
    space_id = validate_space_id(raw_space.strip())
    from .space_permission_service import require_space_active

    try:
        await require_space_active(tenant_id, space_id)
    except PermissionDeniedError as exc:
        raise ServiceUnavailableError(
            message=_err("err.open_api.space_disabled", "领域空间已停用")
        ) from exc
    return tenant_id, space_id


async def _load_space_kbs(tenant_id: str, space_id: str) -> list[dict[str, Any]]:
    """读取空间内未删除知识库（只取公开定位字段）。"""
    from ..models.knowledge_info import KnowledgeInfo

    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(KnowledgeInfo).where(
                    KnowledgeInfo.tenant_id == tenant_id,
                    KnowledgeInfo.space_id == space_id,
                    KnowledgeInfo.is_deleted == 0,
                ).order_by(KnowledgeInfo.id)
            )
        ).scalars().all()
    out: list[dict[str, Any]] = []
    for row in rows:
        kb_type = str(getattr(row, "kb_type", "") or "lightrag")
        if not kb_type:
            kb_type = await get_kb_type(tenant_id, row.id)
        out.append({"id": str(row.id), "kb_type": kb_type})
    return out


def _make_data_source_service():
    from .data_source_service import DataSourceService

    return DataSourceService()


def _make_virtual_publication_service():
    from .virtual_semantic_publication_service import VirtualSemanticPublicationService

    return VirtualSemanticPublicationService()


def _make_structured_asset_service():
    from .structured_data_asset_service import StructuredDataAssetService

    return StructuredDataAssetService()


def _make_abstract_schema_service():
    from .abstract_schema_service import AbstractSchemaService

    return AbstractSchemaService()


async def _load_ontology_graph(
    tenant_id: str, kb_id: str, data_source_id: str
) -> dict[str, Any]:
    from .ontology_data_assets import get_data_assets

    return await get_data_assets(tenant_id, kb_id, data_source_id)


async def _load_lineage_edges(tenant_id: str, kb_id: str) -> list[dict[str, Any]]:
    from .lineage_edge_service import LineageEdgeService

    async with get_db_session() as session:
        result = await LineageEdgeService(session).list(tenant_id, kb_id)
    return list((result or {}).get("items") or [])


async def _load_metric_proposals(tenant_id: str, kb_id: str) -> list[dict[str, Any]]:
    from ..repository.metric_proposal_repository import MetricProposalRepository

    async with get_db_session() as session:
        rows = await MetricProposalRepository(session).list_for_kb(
            tenant_id, kb_id, limit=200
        )
    return [row.to_dict() for row in rows]


# ---------------------------------------------------------------------------
# 内部资产记录：``_meta`` 仅供组装与子资源使用，绝不进入公开响应。
# ---------------------------------------------------------------------------

def _asset(
    *,
    asset_id: str,
    kind: str,
    display_name: str,
    status: str,
    space_id: str,
    kb_id: str,
    kb_type: str,
    summary: dict[str, Any],
    payload: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": asset_id,
        "kind": kind,
        "display_name": str(display_name or kind),
        "status": str(status or "available"),
        "space_id": space_id,
        "kb_id": kb_id,
        "kb_type": kb_type or "lightrag",
        "summary": _redact(summary or {}),
        "payload": _redact(payload or {}),
        "_meta": meta or {},
    }


def _location(asset: dict[str, Any], extra: dict[str, Any] | None = None) -> dict[str, Any]:
    loc: dict[str, Any] = {
        "space_id": asset["space_id"],
        "knowledge_base_id": asset["kb_id"],
        "asset_id": asset["id"],
    }
    meta = asset.get("_meta") or {}
    if meta.get("data_source_id"):
        loc["data_source_id"] = meta["data_source_id"]
    if meta.get("table"):
        loc["table"] = meta["table"]
    if meta.get("column"):
        loc["column"] = meta["column"]
    if meta.get("metric_name"):
        loc["metric"] = meta["metric_name"]
    if meta.get("from_table"):
        loc["from_table"] = meta["from_table"]
    if meta.get("to_table"):
        loc["to_table"] = meta["to_table"]
    if extra:
        loc.update(extra)
    return _redact(loc)


def _shell(asset: dict[str, Any]) -> dict[str, Any]:
    space_id = asset["space_id"]
    kb_id = asset["kb_id"]
    return {
        "object": _OBJECT,
        "schema_version": _SCHEMA_VERSION,
        "id": asset["id"],
        "kind": asset["kind"],
        "display_name": asset["display_name"],
        "status": asset["status"],
        "summary": asset["summary"],
        "space_id": space_id,
        "knowledge_base_id": kb_id,
        "kb_type": asset["kb_type"],
        "location": _location(asset),
        "links": {
            "self": f"/open/v1/spaces/{space_id}/data-assets/{asset['id']}",
            "columns": f"/open/v1/spaces/{space_id}/data-assets/{asset['id']}/columns",
            "lineage": f"/open/v1/spaces/{space_id}/data-assets/{asset['id']}/lineage",
            "profile": f"/open/v1/spaces/{space_id}/data-assets/{asset['id']}/profile",
        },
    }


class _CatalogBuilder:
    """汇总一个空间内所有知识库的数据资产；所有外部读取失败均降级为空项。"""

    def __init__(self, tenant_id: str, space_id: str) -> None:
        self.tenant_id = tenant_id
        self.space_id = space_id
        self.assets: dict[str, dict[str, Any]] = {}
        self._table_meta: dict[str, dict[str, Any]] = {}

    def put(self, asset: dict[str, Any]) -> None:
        self.assets.setdefault(asset["id"], asset)

    def _table(
        self,
        *,
        kb_id: str,
        kb_type: str,
        data_source_id: str,
        table_key: str,
        display_name: str,
        status: str,
        columns: list[dict[str, Any]],
        payload_extra: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        table_id = _asset_id("table", kb_id, data_source_id, table_key)
        existing = self._table_meta.get(table_id)
        if existing is not None:
            merged = {c["name"]: c for c in existing["columns"]}
            for col in columns:
                merged.setdefault(col["name"], col)
            merged_list = list(merged.values())
            existing["columns"] = merged_list
            asset = self.assets[table_id]
            asset["_meta"]["columns"] = merged_list
            if payload_extra:
                existing["payload"].update(_redact(payload_extra))
            return asset

        summary = {
            "table": display_name,
            "column_count": len(columns),
            "data_source_id": data_source_id or None,
        }
        payload = {
            "table": display_name,
            "column_count": len(columns),
            "columns_preview": [c["name"] for c in columns[:20]],
            **(payload_extra or {}),
        }
        asset = _asset(
            asset_id=table_id,
            kind="table",
            display_name=display_name,
            status=status,
            space_id=self.space_id,
            kb_id=kb_id,
            kb_type=kb_type,
            summary=summary,
            payload=payload,
            meta={
                "data_source_id": data_source_id or "",
                "table": display_name,
                "table_key": table_key,
                "columns": columns,
            },
        )
        self.put(asset)
        self._table_meta[table_id] = {
            "columns": list(columns),
            "payload": payload,
            "display_name": display_name,
            "table_key": table_key,
        }
        return asset

    def _column_assets(self, kb_id: str, kb_type: str, table_asset: dict[str, Any]) -> None:
        meta = table_asset.get("_meta") or {}
        table_name = meta.get("table") or table_asset["display_name"]
        data_source_id = meta.get("data_source_id") or ""
        table_key = meta.get("table_key") or table_name
        for col in meta.get("columns") or []:
            col_name = str(col.get("name") or "")
            if not col_name:
                continue
            col_id = _asset_id("column", kb_id, data_source_id, table_key, col_name)
            payload = {**col, "table": table_name}
            asset = _asset(
                asset_id=col_id,
                kind="column",
                display_name=f"{table_name}.{col_name}",
                status="available",
                space_id=self.space_id,
                kb_id=kb_id,
                kb_type=kb_type,
                summary={
                    "table": table_name,
                    "column": col_name,
                    "type": col.get("type"),
                    "data_source_id": data_source_id or None,
                },
                payload=payload,
                meta={
                    "data_source_id": data_source_id,
                    "table": table_name,
                    "column": col_name,
                    "column_payload": payload,
                },
            )
            self.put(asset)

    def _lineage(
        self,
        *,
        kb_id: str,
        kb_type: str,
        data_source_id: str,
        from_table: str,
        from_column: str,
        to_table: str,
        to_column: str,
        origin: str,
        note: Any = None,
        stale: Any = None,
        confidence: Any = None,
        last_seen_at: Any = None,
    ) -> None:
        names = [from_table, from_column, to_table, to_column]
        if not all(str(name or "").strip() for name in names):
            return
        from_table, from_column, to_table, to_column = [str(n).strip() for n in names]
        lineage_id = _asset_id(
            "lineage", kb_id, data_source_id, from_table, from_column,
            to_table, to_column,
        )
        payload = {
            "from_table": from_table,
            "from_column": from_column,
            "to_table": to_table,
            "to_column": to_column,
            "origin": str(origin or "unknown"),
            "note": note,
            "confidence": confidence,
            "last_seen_at": _iso(last_seen_at),
            "stale": bool(stale) if stale is not None else None,
            "data_source_id": data_source_id or None,
        }
        existing = self.assets.get(lineage_id)
        if existing is not None:
            if payload.get("note"):
                existing["payload"]["note"] = payload["note"]
            if stale is not None:
                existing["payload"]["stale"] = bool(stale)
            if last_seen_at is not None:
                existing["payload"]["last_seen_at"] = _iso(last_seen_at)
            return
        display = f"{from_table}.{from_column} -> {to_table}.{to_column}"
        asset = _asset(
            asset_id=lineage_id,
            kind="lineage",
            display_name=display,
            status="available",
            space_id=self.space_id,
            kb_id=kb_id,
            kb_type=kb_type,
            summary={
                "from_table": from_table,
                "from_column": from_column,
                "to_table": to_table,
                "to_column": to_column,
                "origin": payload["origin"],
                "stale": payload["stale"],
            },
            payload=payload,
            meta={
                "data_source_id": data_source_id or "",
                "from_table": from_table,
                "from_column": from_column,
                "to_table": to_table,
                "to_column": to_column,
            },
        )
        self.put(asset)

    async def _build_for_kb(self, kb: dict[str, Any]) -> None:
        kb_id = str(kb["id"])
        kb_type = str(kb.get("kb_type") or "lightrag")
        data_sources: list[dict[str, Any]] = []
        try:
            listed = await _make_data_source_service().list_sources(
                self.tenant_id, kb_id
            )
            data_sources = [
                item for item in (listed or {}).get("items") or []
                if isinstance(item, dict) and item.get("id")
            ]
        except Exception as exc:  # noqa: BLE001 — 单个 KB 读取失败不阻断其它资产
            logger.warning("开放数据资产读取数据源失败 kb=%s: %s", kb_id, exc)

        for item in data_sources:
            ds_id = str(item.get("id") or "")
            public = _project(item, _PUBLIC_DATA_SOURCE_KEYS)
            public["data_source_id"] = ds_id
            asset = _asset(
                asset_id=_asset_id("ds", kb_id, ds_id),
                kind="data_source",
                display_name=str(item.get("name") or ds_id),
                status=str(item.get("status") or "available"),
                space_id=self.space_id,
                kb_id=kb_id,
                kb_type=kb_type,
                summary={
                    "access_type": public.get("access_type"),
                    "document_count": int(public.get("document_count") or 0),
                    "has_schema": bool(public.get("has_schema")),
                    "virtual_active": bool(public.get("virtual_active")),
                },
                payload=public,
                meta={"data_source_id": ds_id},
            )
            self.put(asset)

        # 1) 本体数据资产子图（database 数据源）
        for ds in data_sources:
            if str(ds.get("access_type") or "") != "database":
                continue
            ds_id = str(ds.get("id") or "")
            await self._add_ontology_graph(kb_id, kb_type, ds_id)

        # 2) 虚拟语义发布契约（只读 active 发布）
        try:
            virtual_list = await _make_virtual_publication_service().list_publications(
                self.tenant_id, kb_id
            )
            for pub in (virtual_list or {}).get("items") or []:
                if not isinstance(pub, dict):
                    continue
                if str(pub.get("status") or "") != "active":
                    continue
                self._add_virtual_publication(kb_id, kb_type, pub)
        except Exception as exc:  # noqa: BLE001
            logger.warning("开放数据资产读取虚拟语义发布失败 kb=%s: %s", kb_id, exc)

        # 3) 结构化文件表格 / 受管发布
        try:
            structured = await _make_structured_asset_service().list_publications(
                self.tenant_id, kb_id
            )
            for item in (structured or {}).get("items") or []:
                if not isinstance(item, dict):
                    continue
                if str(item.get("status") or "") != "active":
                    continue
                self._add_structured_publication(kb_id, kb_type, item)
        except Exception as exc:  # noqa: BLE001
            logger.warning("开放数据资产读取结构化发布失败 kb=%s: %s", kb_id, exc)

        # 4) 血缘边表（补充人工/平台导入的列级血缘）
        try:
            edges = await _load_lineage_edges(self.tenant_id, kb_id)
            for edge in edges:
                if not isinstance(edge, dict):
                    continue
                self._lineage(
                    kb_id=kb_id,
                    kb_type=kb_type,
                    data_source_id=str(edge.get("data_source_id") or ""),
                    from_table=str(edge.get("from_table") or ""),
                    from_column=str(edge.get("from_column") or ""),
                    to_table=str(edge.get("to_table") or ""),
                    to_column=str(edge.get("to_column") or ""),
                    origin=str(edge.get("origin") or "manual"),
                    note=edge.get("note"),
                    stale=edge.get("stale"),
                    last_seen_at=edge.get("last_seen_at"),
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("开放数据资产读取血缘边失败 kb=%s: %s", kb_id, exc)

        # 5) 指标：抽象 Schema 指标 + 指标提案
        await self._add_metrics(kb_id, kb_type)

        # 表 → 列资产（在所有来源合并完成后统一生成，避免重复）
        table_ids = [
            aid for aid, asset in self.assets.items()
            if asset["kb_id"] == kb_id and asset["kind"] == "table"
        ]
        for table_id in sorted(table_ids):
            self._column_assets(kb_id, kb_type, self.assets[table_id])

    async def _add_ontology_graph(
        self, kb_id: str, kb_type: str, ds_id: str
    ) -> None:
        try:
            graph = await _load_ontology_graph(self.tenant_id, kb_id, ds_id) or {}
        except Exception as exc:  # noqa: BLE001 — Neo4j 降级不影响其它资产
            logger.warning(
                "开放数据资产读取图投影失败 kb=%s ds=%s: %s", kb_id, ds_id, exc
            )
            return
        for node in graph.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            table = str(node.get("table") or "").strip()
            if not table:
                continue
            columns = _normalize_columns(node.get("attributes"))
            self._table(
                kb_id=kb_id,
                kb_type=kb_type,
                data_source_id=ds_id,
                table_key=table,
                display_name=table,
                status="available",
                columns=columns,
                payload_extra={
                    "entity_name": str(node.get("entity_name") or ""),
                    "schema_version": node.get("schema_version"),
                    "column_count": len(columns),
                },
            )
        for edge in graph.get("edges") or []:
            if not isinstance(edge, dict):
                continue
            from_table = str(edge.get("from_table") or "").strip()
            to_table = str(edge.get("to_table") or "").strip()
            origin = str(edge.get("origin") or "graph")
            confidence = edge.get("confidence")
            for pair in edge.get("column_map") or []:
                if not isinstance(pair, dict):
                    continue
                self._lineage(
                    kb_id=kb_id,
                    kb_type=kb_type,
                    data_source_id=ds_id,
                    from_table=from_table,
                    from_column=str(pair.get("from_column") or ""),
                    to_table=to_table,
                    to_column=str(pair.get("to_column") or ""),
                    origin=origin,
                    confidence=confidence,
                )

    def _add_virtual_publication(
        self, kb_id: str, kb_type: str, pub: dict[str, Any]
    ) -> None:
        ds_id = str(pub.get("data_source_id") or "")
        schema_name = str(pub.get("schema_name") or "").strip()
        contract = pub.get("column_contract") if isinstance(
            pub.get("column_contract"), dict
        ) else {}
        table_names: list[str] = []
        for raw_table in pub.get("table_allowlist") or []:
            table = str(raw_table or "").strip()
            if table and table not in table_names:
                table_names.append(table)
        contract_table_keys = [str(key) for key in contract if isinstance(key, str)]
        for table in contract_table_keys:
            if table not in table_names:
                table_names.append(table)
        for table in table_names:
            lookup_key = self._contract_key(table, schema_name, contract_table_keys)
            raw_cols = contract.get(lookup_key) if lookup_key else None
            columns: list[dict[str, Any]] = []
            if isinstance(raw_cols, list):
                for raw in raw_cols:
                    if isinstance(raw, dict):
                        col = _project(raw, _PUBLIC_COLUMN_KEYS)
                        if col.get("name"):
                            columns.append(col)
                    elif isinstance(raw, str) and raw.strip():
                        columns.append({"name": raw.strip()})
            elif isinstance(raw_cols, dict):
                for col_name, meta in raw_cols.items():
                    entry = dict(meta) if isinstance(meta, dict) else {}
                    entry["name"] = str(col_name)
                    col = _project(entry, _PUBLIC_COLUMN_KEYS)
                    if col.get("name"):
                        columns.append(col)
            self._table(
                kb_id=kb_id,
                kb_type=kb_type,
                data_source_id=ds_id,
                table_key=table,
                display_name=table,
                status="available",
                columns=_normalize_columns(columns),
                payload_extra={
                    "engine": pub.get("engine"),
                    "schema_name": schema_name,
                    "version": pub.get("version"),
                    "published_at": _iso(pub.get("published_at")),
                    "source_kind": "virtual_publication",
                    "column_count": len(columns),
                },
            )
        for join in pub.get("join_allowlist") or []:
            if not isinstance(join, dict):
                continue
            self._lineage(
                kb_id=kb_id,
                kb_type=kb_type,
                data_source_id=ds_id,
                from_table=str(join.get("left_table") or ""),
                from_column=str(join.get("left_column") or ""),
                to_table=str(join.get("right_table") or ""),
                to_column=str(join.get("right_column") or ""),
                origin="virtual_contract",
            )

    @staticmethod
    def _contract_key(
        table: str, schema_name: str, keys: list[str]
    ) -> str | None:
        if table in keys:
            return table
        if schema_name:
            qualified = f"{schema_name}.{table}"
            if qualified in keys:
                return qualified
        short = table.rsplit(".", 1)[-1]
        for key in keys:
            if key.rsplit(".", 1)[-1] == short:
                return key
        return None

    def _add_structured_publication(
        self, kb_id: str, kb_type: str, item: dict[str, Any]
    ) -> None:
        ds_id = str(item.get("data_source_id") or "")
        asset_key = str(item.get("asset_id") or item.get("id") or "")
        display_name = str(item.get("display_name") or "").strip()
        if not display_name:
            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            display_name = str(source.get("file_name") or "").strip() or "Structured Table"
        source_table = str(item.get("source_table") or "").strip()
        source_schema = str(item.get("source_schema") or "").strip()
        table_key = (
            f"managed:{source_schema}.{source_table}"
            if source_table else f"file:{asset_key}"
        )
        if source_table:
            public_table = (
                f"{source_schema}.{source_table}" if source_schema else source_table
            )
        else:
            public_table = display_name
        transform = item.get("transform") if isinstance(item.get("transform"), dict) else {}
        columns = _normalize_columns(transform.get("columns"))
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        public_source = {
            key: source.get(key)
            for key in ("document_id", "file_name", "sheet", "sheet_index", "table_index")
            if source.get(key) is not None
        }
        payload_extra = {
            "source_kind": str(item.get("source_kind") or "file_table"),
            "source": _redact(public_source),
            "row_count": int(item.get("row_count") or 0),
            "column_count": len(columns),
            "active_version": item.get("active_version"),
            "published_at": _iso(item.get("published_at")),
            "description": str(transform.get("description") or ""),
        }
        if source_table:
            payload_extra["source_table"] = public_table
        self._table(
            kb_id=kb_id,
            kb_type=kb_type,
            data_source_id=ds_id,
            table_key=table_key,
            display_name=public_table,
            status="available",
            columns=columns,
            payload_extra=payload_extra,
        )

    async def _add_metrics(self, kb_id: str, kb_type: str) -> None:
        try:
            abstract = await _make_abstract_schema_service().get(
                self.tenant_id, kb_id
            )
            schema = (abstract or {}).get("schema") if isinstance(abstract, dict) else None
            metrics = schema.get("metrics") if isinstance(schema, dict) else []
            for raw in metrics or []:
                if not isinstance(raw, dict):
                    continue
                metric = _project(raw, _PUBLIC_METRIC_KEYS)
                name = str(metric.get("name") or metric.get("display_name") or "").strip()
                if not name:
                    continue
                ds_id = str(metric.get("data_source_id") or "")
                metric["name"] = name
                self._add_metric(
                    kb_id=kb_id,
                    kb_type=kb_type,
                    identity=("abstract", name, ds_id),
                    display_name=str(raw.get("display_name") or name),
                    status=str(raw.get("status") or "available"),
                    payload=metric,
                    ds_id=ds_id,
                    origin="abstract_schema",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("开放数据资产读取指标失败 kb=%s: %s", kb_id, exc)

        try:
            proposals = await _load_metric_proposals(self.tenant_id, kb_id)
            for raw in proposals:
                if not isinstance(raw, dict):
                    continue
                metric = _project(raw, _PUBLIC_METRIC_KEYS)
                name = str(metric.get("name") or "").strip()
                proposal_id = str(raw.get("proposal_id") or raw.get("id") or "").strip()
                if not name:
                    continue
                ds_id = str(metric.get("data_source_id") or "")
                metric["name"] = name
                self._add_metric(
                    kb_id=kb_id,
                    kb_type=kb_type,
                    identity=("proposal", proposal_id or name, ds_id),
                    display_name=name,
                    status=str(raw.get("status") or "pending"),
                    payload=metric,
                    ds_id=ds_id,
                    origin="metric_proposal",
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("开放数据资产读取指标提案失败 kb=%s: %s", kb_id, exc)

    def _add_metric(
        self,
        *,
        kb_id: str,
        kb_type: str,
        identity: tuple[str, ...],
        display_name: str,
        status: str,
        payload: dict[str, Any],
        ds_id: str,
        origin: str,
    ) -> None:
        asset_id = _asset_id("metric", kb_id, *identity)
        asset = _asset(
            asset_id=asset_id,
            kind="metric",
            display_name=display_name,
            status=status,
            space_id=self.space_id,
            kb_id=kb_id,
            kb_type=kb_type,
            summary={
                "name": display_name,
                "unit": payload.get("unit"),
                "data_source_id": ds_id or None,
                "origin": origin,
            },
            payload={**payload, "origin": origin},
            meta={
                "data_source_id": ds_id,
                "metric_name": display_name,
                "origin": origin,
            },
        )
        self.put(asset)

    async def build(self) -> list[dict[str, Any]]:
        kbs = await _load_space_kbs(self.tenant_id, self.space_id)
        for kb in sorted(kbs, key=lambda row: str(row.get("id") or "")):
            await self._build_for_kb(kb)
        return sorted(self.assets.values(), key=lambda item: item["id"])


async def _build_space_assets(
    tenant_id: str, space_id: str, *, apply_overrides: bool = True
) -> list[dict[str, Any]]:
    assets = await _CatalogBuilder(tenant_id, space_id).build()
    if not apply_overrides:
        return assets
    overrides = await _load_overrides(tenant_id, space_id)
    return _apply_overrides(assets, overrides)


def _parse_kind_filter(raw: Any) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    kind = str(raw).strip().lower()
    if kind not in DATA_ASSET_KINDS:
        raise InvalidParameterError(
            message=_err("err.open_api.data_asset_kind_invalid", "数据资产 kind 不合法")
        )
    return kind


def _parse_keyword(raw: Any) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    keyword = str(raw).strip()
    if len(keyword) > 200:
        raise InvalidParameterError(
            message=_err("err.open_api.keyword_too_long", "keyword 最长 200 字符")
        )
    return keyword.casefold()


def _find_asset(assets: list[dict[str, Any]], asset_id: str) -> dict[str, Any]:
    for asset in assets:
        if asset["id"] == asset_id:
            return asset
    raise ResourceNotFoundError(
        message=_err("err.open_api.data_asset_not_found", "数据资产不存在")
    )


async def _load_overrides(tenant_id: str, space_id: str) -> dict[str, dict[str, Any]]:
    """读取空间内数据资产治理覆盖层记录。"""
    from ..models.data_asset_override import DataAssetOverride

    async with get_db_session() as session:
        rows = (
            await session.execute(
                select(DataAssetOverride).where(
                    DataAssetOverride.tenant_id == tenant_id,
                    DataAssetOverride.space_id == space_id,
                )
            )
        ).scalars().all()
    return {
        str(row.asset_id): {
            "display_name": row.display_name,
            "description": row.description,
            "status": row.status,
            "is_deleted": int(row.is_deleted or 0),
        }
        for row in rows
    }


def _apply_overrides(
    assets: list[dict[str, Any]], overrides: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for asset in assets:
        override = overrides.get(asset["id"])
        if override and override.get("is_deleted"):
            continue
        if override:
            if override.get("display_name"):
                asset["display_name"] = override["display_name"]
            if override.get("description") is not None:
                asset["summary"]["description"] = override["description"]
                asset["payload"]["description"] = override["description"]
            if override.get("status"):
                asset["status"] = override["status"]
        out.append(asset)
    return out


_UNSET = object()


async def _upsert_override(
    tenant_id: str,
    space_id: str,
    asset: dict[str, Any],
    *,
    display_name: Any = _UNSET,
    description: Any = _UNSET,
    status: Any = _UNSET,
    is_deleted: Any = _UNSET,
) -> None:
    from ..models.data_asset_override import DataAssetOverride

    async with get_db_session() as session:
        row = (
            await session.execute(
                select(DataAssetOverride).where(
                    DataAssetOverride.tenant_id == tenant_id,
                    DataAssetOverride.space_id == space_id,
                    DataAssetOverride.asset_id == asset["id"],
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = DataAssetOverride(
                tenant_id=tenant_id,
                space_id=space_id,
                asset_id=asset["id"],
                kind=str(asset.get("kind") or "unknown"),
                is_deleted=0,
            )
            session.add(row)
        row.kind = str(asset.get("kind") or row.kind or "unknown")
        if display_name is not _UNSET:
            row.display_name = display_name
        if description is not _UNSET:
            row.description = description
        if status is not _UNSET:
            row.status = status
        if is_deleted is not _UNSET:
            row.is_deleted = int(is_deleted)
        await session.flush()


async def _find_underlying_asset(
    tenant_id: str, space_id: str, asset_id: str
) -> dict[str, Any]:
    """按派生来源查找资产（不受治理覆盖层隐藏影响）。"""
    assets = await _CatalogBuilder(tenant_id, space_id).build()
    return _find_asset(assets, asset_id)


async def _write_asset_response(
    tenant_id: str, space_id: str, asset_id: str, operation: str
) -> dict[str, Any]:
    assets = await _build_space_assets(tenant_id, space_id)
    asset = _find_asset(assets, asset_id)
    shell = _shell(asset)
    shell["object"] = _OBJECT
    shell["space_id"] = space_id
    shell["payload"] = asset["payload"]
    shell["operation"] = operation
    return shell


def _lineage_items_for_asset(
    assets: list[dict[str, Any]], asset: dict[str, Any], direction: str
) -> list[dict[str, Any]]:
    meta = asset.get("_meta") or {}
    kb_id = asset["kb_id"]
    ds_id = meta.get("data_source_id") or ""
    table = meta.get("table")
    column = meta.get("column")
    out: list[dict[str, Any]] = []
    for candidate in assets:
        if candidate["kind"] != "lineage" or candidate["kb_id"] != kb_id:
            continue
        edge = candidate["payload"]
        edge_ds = edge.get("data_source_id") or ""
        if ds_id and edge_ds and edge_ds != ds_id:
            continue
        if asset["kind"] == "lineage":
            if candidate["id"] == asset["id"]:
                out.append(edge)
            continue
        if asset["kind"] == "data_source":
            if not ds_id or edge_ds == ds_id:
                out.append(edge)
            continue
        if table is not None:
            fwd = edge.get("from_table") == table and (
                column is None or edge.get("from_column") == column
            )
            rev = edge.get("to_table") == table and (
                column is None or edge.get("to_column") == column
            )
            if direction == "downstream" and fwd:
                out.append(edge)
            elif direction == "upstream" and rev:
                out.append(edge)
            elif direction == "both" and (fwd or rev):
                out.append(edge)
            continue
        if asset["kind"] == "metric":
            continue
    return out


async def list_data_assets(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, space_id = await _resolve_space_scope(
        request, data, "open_api_list_data_assets"
    )
    kind_filter = _parse_kind_filter(data.get("kind"))
    keyword = _parse_keyword(data.get("keyword"))
    kb_filter = None
    if data.get("knowledge_base_id") not in (None, ""):
        kb_filter = validate_resource_id(
            data.get("knowledge_base_id"), field="knowledge_base_id"
        )
    ds_filter = None
    if data.get("data_source_id") not in (None, ""):
        ds_filter = validate_resource_id(
            data.get("data_source_id"), field="data_source_id"
        )
    page_size = _clamp_int(data.get("page_size"), default=20, low=1, high=100)
    cursor = str(data.get("cursor") or "").strip()
    if cursor:
        runtime._cursor_decode(cursor)

    assets = await _build_space_assets(tenant_id, space_id)
    if kind_filter:
        assets = [item for item in assets if item["kind"] == kind_filter]
    if kb_filter:
        assets = [item for item in assets if item["kb_id"] == kb_filter]
    if ds_filter:
        assets = [
            item for item in assets
            if (item.get("_meta") or {}).get("data_source_id") == ds_filter
        ]
    if keyword:
        assets = [
            item for item in assets
            if keyword in f"{item['display_name']} {item['id']}".casefold()
        ]
    total = len(assets)
    if cursor:
        last_id = runtime._cursor_decode(cursor)
        assets = [item for item in assets if item["id"] > last_id]
    page = assets[:page_size]
    next_cursor = None
    if len(assets) > page_size and page:
        next_cursor = runtime._cursor_encode(page[-1]["id"])
    return {
        "object": _LIST_OBJECT,
        "schema_version": _SCHEMA_VERSION,
        "space_id": space_id,
        "items": [_shell(asset) for asset in page],
        "next_cursor": next_cursor,
        "total": total,
    }


async def _load_asset_for_request(
    request: CapabilityRequest, data: dict[str, Any], action: str
) -> tuple[str, str, dict[str, Any], list[dict[str, Any]]]:
    tenant_id, space_id = await _resolve_space_scope(request, data, action)
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    assets = await _build_space_assets(tenant_id, space_id)
    return tenant_id, space_id, _find_asset(assets, asset_id), assets


async def get_data_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    _tenant_id, space_id, asset, _assets = await _load_asset_for_request(
        request, data, "open_api_get_data_asset"
    )
    shell = _shell(asset)
    shell["object"] = _OBJECT
    shell["space_id"] = space_id
    shell["payload"] = asset["payload"]
    return shell


async def get_data_asset_columns(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    _tenant_id, space_id, asset, _assets = await _load_asset_for_request(
        request, data, "open_api_get_data_asset_columns"
    )
    meta = asset.get("_meta") or {}
    if asset["kind"] == "table":
        columns = list(meta.get("columns") or [])
    elif asset["kind"] == "column":
        columns = [meta.get("column_payload") or asset["payload"]]
    else:
        raise ResourceNotFoundError(
            message=_err("err.open_api.data_asset_not_found", "数据资产不存在")
        )
    items = [
        _redact({
            "name": col.get("name"),
            "type": col.get("type"),
            "unit": col.get("unit"),
            "description": col.get("description"),
            "nullable": col.get("nullable"),
            "is_pk": col.get("is_pk"),
            "primary_key": col.get("primary_key"),
            "display_name": col.get("display_name"),
        })
        for col in columns
    ]
    return {
        "object": "data_asset_column_list",
        "schema_version": _SCHEMA_VERSION,
        "space_id": space_id,
        "asset_id": asset["id"],
        "kind": asset["kind"],
        "items": items,
        "total": len(items),
    }


async def get_data_asset_lineage(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    direction = str(data.get("direction") or "both").strip().lower()
    if direction not in _DIRECTIONS:
        raise InvalidParameterError(
            message=_err("err.open_api.data_asset_direction_invalid", "direction 不合法")
        )
    _tenant_id, space_id, asset, assets = await _load_asset_for_request(
        request, data, "open_api_get_data_asset_lineage"
    )
    edges = _lineage_items_for_asset(assets, asset, direction)
    items = [_redact(edge) for edge in edges]
    return {
        "object": "data_asset_lineage",
        "schema_version": _SCHEMA_VERSION,
        "space_id": space_id,
        "asset_id": asset["id"],
        "kind": asset["kind"],
        "direction": direction,
        "items": items,
        "total": len(items),
    }


async def get_data_asset_profile(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    _tenant_id, space_id, asset, assets = await _load_asset_for_request(
        request, data, "open_api_get_data_asset_profile"
    )
    meta = asset.get("_meta") or {}
    kind = asset["kind"]
    payload: dict[str, Any]
    if kind == "table":
        table_assets = [
            item for item in assets
            if item["kind"] == "table" and item["kb_id"] == asset["kb_id"]
        ]
        payload = {
            "table": meta.get("table") or asset["display_name"],
            "entity_name": asset["payload"].get("entity_name"),
            "schema_version": asset["payload"].get("schema_version"),
            "row_count": asset["payload"].get("row_count"),
            "column_count": len(meta.get("columns") or []),
            "columns": [c.get("name") for c in (meta.get("columns") or [])],
            "source_kind": asset["payload"].get("source_kind"),
            "related_tables_count": len(table_assets),
        }
    elif kind == "column":
        payload = dict(meta.get("column_payload") or asset["payload"])
    elif kind == "data_source":
        ds_id = meta.get("data_source_id") or ""
        kb_assets = [item for item in assets if item["kb_id"] == asset["kb_id"]]
        related = [
            item for item in kb_assets
            if item["kind"] == "metric"
            or (item.get("_meta") or {}).get("data_source_id") == ds_id
        ]
        payload = {
            "data_source_id": ds_id,
            "access_type": asset["payload"].get("access_type"),
            "table_count": sum(1 for item in related if item["kind"] == "table"),
            "column_count": sum(1 for item in related if item["kind"] == "column"),
            "metric_count": sum(1 for item in related if item["kind"] == "metric"),
            "lineage_count": sum(1 for item in related if item["kind"] == "lineage"),
        }
    elif kind == "metric":
        payload = {
            "name": asset["display_name"],
            "status": asset["status"],
            "definition": asset["payload"],
        }
    else:
        payload = {
            "from_table": meta.get("from_table"),
            "from_column": meta.get("from_column"),
            "to_table": meta.get("to_table"),
            "to_column": meta.get("to_column"),
            "origin": asset["payload"].get("origin"),
        }
    return {
        "object": "data_asset_profile",
        "schema_version": _SCHEMA_VERSION,
        "space_id": space_id,
        "asset_id": asset["id"],
        "kind": kind,
        "payload": _redact(payload),
    }


def _parse_optional_text(
    value: Any, *, field: str, max_length: int, allow_empty_as_clear: bool = False
) -> str | None:
    if not isinstance(value, str):
        raise InvalidParameterError(
            message=_err(
                "err.open_api.data_asset_field_not_string",
                f"{field} 必须为字符串",
                field=field,
            ),
            details={"field": field, "reason": "not_string"},
        )
    text = value.strip()
    if not text and allow_empty_as_clear:
        return None
    if len(text) > max_length:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.data_asset_field_too_long",
                f"{field} 最长 {max_length} 字符",
                field=field,
                max_length=max_length,
            ),
            details={"field": field, "reason": "too_long"},
        )
    return text or None


async def manage_data_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    """设置数据资产的展示名/描述（写入治理覆盖层，不修改底层派生来源）。"""
    tenant_id, space_id = await _resolve_space_scope(
        request, data, "open_api_manage_data_asset"
    )
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    if "display_name" not in data and "description" not in data:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.data_asset_update_empty",
                "至少需要提供 display_name 或 description",
            ),
            details={"field": "display_name/description", "reason": "empty_update"},
        )
    display_name = _UNSET
    description = _UNSET
    if "display_name" in data:
        parsed_name = _parse_optional_text(
            data.get("display_name"), field="display_name", max_length=255
        )
        if parsed_name is None:
            raise InvalidParameterError(
                message=_err(
                    "err.open_api.data_asset_display_name_empty",
                    "display_name 不能为空",
                ),
                details={"field": "display_name", "reason": "empty"},
            )
        display_name = parsed_name
    if "description" in data:
        description = _parse_optional_text(
            data.get("description"),
            field="description",
            max_length=2000,
            allow_empty_as_clear=True,
        )
    asset = await _find_underlying_asset(tenant_id, space_id, asset_id)
    await _upsert_override(
        tenant_id,
        space_id,
        asset,
        display_name=display_name,
        description=description,
        is_deleted=0,
    )
    return await _write_asset_response(
        tenant_id, space_id, asset_id, "manage"
    )


async def publish_data_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    """发布数据资产（覆盖层状态置为 published）。"""
    tenant_id, space_id = await _resolve_space_scope(
        request, data, "open_api_publish_data_asset"
    )
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    asset = await _find_underlying_asset(tenant_id, space_id, asset_id)
    await _upsert_override(
        tenant_id, space_id, asset, status="published", is_deleted=0
    )
    return await _write_asset_response(
        tenant_id, space_id, asset_id, "publish"
    )


async def archive_data_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    """归档数据资产（覆盖层状态置为 archived）。"""
    tenant_id, space_id = await _resolve_space_scope(
        request, data, "open_api_archive_data_asset"
    )
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    asset = await _find_underlying_asset(tenant_id, space_id, asset_id)
    await _upsert_override(
        tenant_id, space_id, asset, status="archived", is_deleted=0
    )
    return await _write_asset_response(
        tenant_id, space_id, asset_id, "archive"
    )


async def delete_data_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    """软删除数据资产视图（覆盖层隐藏，不删除底层数据）。"""
    tenant_id, space_id = await _resolve_space_scope(
        request, data, "open_api_delete_data_asset"
    )
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    asset = await _find_underlying_asset(tenant_id, space_id, asset_id)
    await _upsert_override(tenant_id, space_id, asset, is_deleted=1)
    return {
        "object": _OBJECT,
        "schema_version": _SCHEMA_VERSION,
        "id": asset_id,
        "kind": asset["kind"],
        "space_id": space_id,
        "deleted": True,
    }


__all__ = [
    "DATA_ASSET_KINDS",
    "archive_data_asset",
    "delete_data_asset",
    "get_data_asset",
    "get_data_asset_columns",
    "get_data_asset_lineage",
    "get_data_asset_profile",
    "list_data_assets",
    "manage_data_asset",
    "publish_data_asset",
]
