"""开放 API 编译资产读取（空间作用域，普通 Key / 超管 Key 共用）。

对外统一以「资产」描述知识库编译产物，按 ``kb_type`` 暴露不同 ``kind``：

* ``lightrag`` / ``jonex_logic``：``compiled_schema``、``ontology_types``、
  ``ontology_graph``，规则审查库额外提供 ``review_rules``；
* ``openkb`` / ``jonex_wiki``：``wiki_index``、``wiki_graph``、``wiki_page``。

列表只返回摘要，详情返回类型化 ``payload``；大对象支持子资源 / 游标分页 /
截断参数。所有输出都经公开字段投影与内部字段递归剔除，不暴露图数据库内部 ID、
租户 ID、存储键或对象存储直链。
"""
from __future__ import annotations

import hashlib
from typing import Any

from jonex_core.capability.models import CapabilityRequest
from jonex_core.common.exceptions import (
    InvalidParameterError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.open_api_space_scope import validate_resource_id

from . import open_api_service as runtime
from .kb_type_service import get_kb_type

_OBJECT = "compile_asset"
_LIST_OBJECT = "compile_asset_list"
_SCHEMA_VERSION = "1.0"

#: 全局 kind 枚举（对外契约文档同步此表）。
COMPILE_ASSET_KINDS: tuple[str, ...] = (
    "compiled_schema",
    "ontology_types",
    "ontology_graph",
    "review_rules",
    "wiki_index",
    "wiki_graph",
    "wiki_page",
)

_KINDS_BY_KB_TYPE: dict[str, tuple[str, ...]] = {
    "lightrag": ("compiled_schema", "ontology_types", "ontology_graph"),
    "jonex_logic": (
        "compiled_schema",
        "ontology_types",
        "ontology_graph",
        "review_rules",
    ),
    "openkb": ("wiki_index", "wiki_graph", "wiki_page"),
    "jonex_wiki": ("wiki_index", "wiki_graph", "wiki_page"),
}

_FIXED_ASSET_KINDS: dict[str, str] = {
    "compiled_schema": "compiled_schema",
    "ontology_types": "ontology_types",
    "ontology_graph": "ontology_graph",
    "review_rules": "review_rules",
    "wiki_index": "wiki_index",
    "wiki_graph": "wiki_graph",
}

_ASSET_DISPLAY_NAMES: dict[str, str] = {
    "compiled_schema": "Compiled Schema",
    "ontology_types": "Ontology Types",
    "ontology_graph": "Ontology Graph",
    "review_rules": "Review Rules",
    "wiki_index": "Wiki Index",
    "wiki_graph": "Wiki Graph",
    "wiki_page": "Wiki Page",
}

_INTERNAL_KEYS = frozenset({
    "tenant_id",
    "storage_key",
    "file_path",
    "raw_url",
    "object_key",
    "asset_key",
    "bucket",
    "cos_key",
    "neo4j_id",
    "element_id",
    "internal_id",
    "doc_ids",
    "rag_doc_ids",
})

_SCHEMA_INTERNAL_KEYS = _INTERNAL_KEYS | frozenset({
    "prompt_schema",
    "source_object_id",
    "source_attribute_id",
    "source_relation_id",
})

_PUBLIC_ENTITY_TYPE_KEYS = frozenset({
    "name", "display_name", "description", "status", "build_status",
    "instance_count", "attributes", "parent", "parents", "children",
    "aliases", "derived_source_types", "derived_target_types",
})

_PUBLIC_RELATION_TYPE_KEYS = frozenset({
    "name", "display_name", "description", "source", "target",
    "source_display_name", "target_display_name", "cardinality",
    "status", "build_status", "instance_count", "aliases",
    "source_types", "target_types", "derived_source_types",
    "derived_target_types",
})

_PUBLIC_GRAPH_NODE_KEYS = frozenset({
    "id", "name", "type", "aliases", "attributes", "description",
    "confidence",
})
_PUBLIC_GRAPH_EDGE_KEYS = frozenset({
    "source", "source_type", "target", "target_type", "label",
    "confidence", "source_entity", "target_entity",
})
_PUBLIC_WIKI_NODE_KEYS = frozenset({
    "id", "name", "type", "description",
})
_PUBLIC_WIKI_EDGE_KEYS = frozenset({
    "id", "source", "target", "source_entity", "target_entity", "label",
})

_PUBLIC_WIKI_PAGE_KEYS = frozenset({
    "path", "engine_path", "section", "stem", "name", "title", "type",
    "category", "description", "aliases", "tags", "why_visit",
    "limitations", "interpretation_status", "source_ids", "images",
    "references", "bundle_sha",
})

_PUBLIC_IMAGE_KEYS = frozenset({
    "image_idx", "pdf_page", "caption", "label", "mime_type", "width",
    "height", "ext", "asset_ext",
})
_PUBLIC_REFERENCE_KEYS = frozenset({
    "document_id", "excerpts", "claim_count", "start_char", "end_char",
    "file_name", "mime_type",
})

_PUBLIC_RULE_KEYS = frozenset({
    "rule_key", "name", "description", "status", "rule_mode", "text",
    "premises", "conclusion", "structured_rule", "origin", "module",
    "content_revision", "content_hash", "validation_result", "issues",
    "created_at", "updated_at",
})

_SCHEMA_SECTIONS = frozenset({
    "all", "entity_types", "relation_types", "constraints", "disambiguation",
})


def _err(key: str, fallback: str) -> str:
    return translate(key, fallback=fallback)


def _redact(value: Any, keys: frozenset[str] = _INTERNAL_KEYS) -> Any:
    if isinstance(value, dict):
        return {
            key: _redact(item, keys)
            for key, item in value.items()
            if key not in keys
        }
    if isinstance(value, list):
        return [_redact(item, keys) for item in value]
    return value


def _project_list(items: Any, whitelist: frozenset[str]) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict):
            out.append({k: v for k, v in item.items() if k in whitelist})
    return out


def _clamp_int(value: Any, *, default: int, low: int, high: int) -> int:
    return runtime._clamp_int(value, default=default, low=low, high=high)


def _wiki_page_asset_id(path: str) -> str:
    digest = hashlib.sha256(path.encode("utf-8")).hexdigest()[:24]
    return f"wiki_page_{digest}"


def _wiki_section(kb_type: str, entry: dict[str, Any]) -> str:
    section = str(entry.get("section") or "").strip().lower()
    if section in ("summaries", "concepts", "entities"):
        return section
    page_type = str(entry.get("type") or "").strip().lower()
    if kb_type == "jonex_wiki":
        if page_type == "source":
            return "summaries"
        if page_type == "table":
            return "entities"
        return "concepts"
    if page_type == "summary":
        return "summaries"
    if page_type in ("entity", "table"):
        return "entities"
    return "concepts"


def _parse_kind_filter(raw: Any, kb_type: str) -> str | None:
    if raw is None or not str(raw).strip():
        return None
    kind = str(raw).strip().lower()
    if kind not in COMPILE_ASSET_KINDS:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_asset_kind_invalid",
                "编译资产 kind 不合法",
            )
        )
    if kind not in _KINDS_BY_KB_TYPE.get(kb_type, ()):
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_asset_kind_unsupported",
                "该知识库类型不支持此编译资产 kind",
            )
        )
    return kind


def _validate_section(raw: Any) -> str:
    section = str(raw or "all").strip().lower()
    if section not in _SCHEMA_SECTIONS:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_asset_section_invalid",
                "section 不合法",
            )
        )
    return section


def _paged_cursor_values(
    items: list[Any], *, page_size: int, cursor: str, key_of
) -> tuple[list[Any], str | None]:
    """按稳定 key 做游标分页；游标为上一页末项 key。"""
    if cursor:
        last_key = runtime._cursor_decode(cursor)
        items = [item for item in items if key_of(item) > last_key]
    page = items[:page_size]
    next_cursor = None
    if len(items) > page_size and page:
        next_cursor = runtime._cursor_encode(str(key_of(page[-1])))
    return page, next_cursor


def _asset_shell(
    *,
    asset_id: str,
    kind: str,
    space_id: str,
    kb_id: str,
    kb_type: str,
    display_name: str,
    summary: dict[str, Any],
    status: str = "available",
) -> dict[str, Any]:
    return {
        "object": _OBJECT,
        "schema_version": _SCHEMA_VERSION,
        "id": asset_id,
        "kind": kind,
        "display_name": display_name,
        "status": status,
        "summary": summary,
        "kb_type": kb_type,
        "location": {
            "space_id": space_id,
            "knowledge_base_id": kb_id,
            "asset_id": asset_id,
        },
        "links": {
            "self": (
                f"/open/v1/spaces/{space_id}/knowledge-bases/"
                f"{kb_id}/compile-assets/{asset_id}"
            ),
        },
    }


async def _load_wiki_pages(
    tenant_id: str, kb_id: str, kb_type: str, parse_service: Any
) -> list[dict[str, Any]]:
    """读取 wiki 页面元数据（不含正文），统一成带稳定 asset_id 的公开条目。"""
    entries: list[dict[str, Any]] = []
    if kb_type == "jonex_wiki":
        outline = await parse_service.get_wiki_outline_for_assets(tenant_id, kb_id)
        raw_pages = (outline or {}).get("pages") or []
        for raw in raw_pages:
            if not isinstance(raw, dict):
                continue
            path = str(raw.get("path") or "").strip()
            if not path:
                continue
            section = _wiki_section(kb_type, raw)
            stem = str(raw.get("stem") or raw.get("name") or "").strip()
            if not stem:
                stem = path[:-3] if path.endswith(".md") else path
            entries.append({
                "path": path,
                "section": section,
                "stem": stem,
                "title": str(raw.get("title") or stem),
                "type": str(raw.get("type") or ""),
                "description": str(raw.get("description") or ""),
            })
    else:
        contents = await parse_service.get_wiki_contents(tenant_id, kb_id)
        for section in ("summaries", "concepts", "entities"):
            for raw in (contents or {}).get(section) or []:
                if not isinstance(raw, dict):
                    continue
                stem = str(raw.get("stem") or raw.get("name") or "").strip()
                if not stem:
                    continue
                entries.append({
                    "path": f"{section}/{stem}",
                    "section": section,
                    "stem": stem,
                    "title": str(raw.get("title") or stem),
                    "type": str(raw.get("type") or ""),
                    "description": str(raw.get("description") or ""),
                })
    # 按稳定 asset_id 排序，保证分页和详情定位一致。
    for entry in entries:
        entry["asset_id"] = _wiki_page_asset_id(entry["path"])
        entry["kind"] = "wiki_page"
    entries.sort(key=lambda item: item["asset_id"])
    return entries


def _wiki_page_summary(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "section": entry.get("section"),
        "stem": entry.get("stem"),
        "title": entry.get("title"),
        "type": entry.get("type"),
        "description": entry.get("description"),
    }


async def _wiki_counts(
    tenant_id: str, kb_id: str, parse_service: Any
) -> dict[str, int]:
    counts = await parse_service.get_wiki_contents(
        tenant_id, kb_id, view="counts"
    ) or {}
    summaries = int(counts.get("summaries") or 0)
    concepts = int(counts.get("concepts") or 0)
    entities = int(counts.get("entities") or 0)
    return {
        "summaries": summaries,
        "concepts": concepts,
        "entities": entities,
        "total": summaries + concepts + entities,
    }


def _schema_counts(schema: dict[str, Any]) -> dict[str, int]:
    return {
        "entity_types": len(schema.get("entity_types") or []),
        "relation_types": len(schema.get("relation_types") or []),
        "constraints": len(schema.get("constraints") or []),
    }


def _schema_summary_from_status(status: dict[str, Any]) -> dict[str, Any]:
    schema = status.get("schema") or {}
    return {
        "freshness": status.get("freshness"),
        "schema_version": status.get("schema_version"),
        "source_type": status.get("source_type"),
        "source_version": status.get("source_version"),
        "compiled_at": status.get("compiled_at"),
        "edited_at": status.get("edited_at"),
        "counts": _schema_counts(schema if isinstance(schema, dict) else {}),
        "stale_doc_types": status.get("stale_doc_types") or [],
    }


async def _rule_report(tenant_id: str, kb_id: str, rules_service: Any) -> dict[str, Any]:
    listed = await rules_service.list_rules(tenant_id, kb_id) or {}
    items = [
        _public_rule(item)
        for item in (listed.get("items") or [])
        if isinstance(item, dict)
    ]
    items.sort(key=lambda item: str(item.get("rule_key") or ""))
    summary = {"error": 0, "warning": 0, "pass": 0, "total": len(items)}
    for item in items:
        result = str(item.get("validation_result") or "pass")
        if result in summary:
            summary[result] += 1
    return {"items": items, "summary": summary}


def _public_rule(item: dict[str, Any]) -> dict[str, Any]:
    projected = {k: v for k, v in item.items() if k in _PUBLIC_RULE_KEYS}
    return _redact(projected)


async def _build_list_assets(
    *,
    tenant_id: str,
    space_id: str,
    kb_id: str,
    kb_type: str,
    parse_service: Any | None = None,
    ontology_compiler: Any | None = None,
    ontology_query: Any | None = None,
    rules_service: Any | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """构建列表资产摘要；返回 ``(资产条目, wiki 页面条目)``。"""
    assets: list[dict[str, Any]] = []
    wiki_pages: list[dict[str, Any]] = []

    def add(kind: str, asset_id: str, summary: dict[str, Any], display_name: str | None = None) -> None:
        assets.append(
            _asset_shell(
                asset_id=asset_id,
                kind=kind,
                space_id=space_id,
                kb_id=kb_id,
                kb_type=kb_type,
                display_name=display_name or _ASSET_DISPLAY_NAMES[kind],
                summary=summary,
            )
        )

    if kb_type in ("lightrag", "jonex_logic"):
        compiler = ontology_compiler or _make_ontology_compiler()
        query = ontology_query or _make_ontology_query()
        status: dict[str, Any] = {}
        try:
            status = await compiler.get_kb_schema_status(tenant_id, kb_id) or {}
        except Exception:  # noqa: BLE001 — 资产摘要读取失败不阻断其它资产
            status = {}
        schema = status.get("schema") if isinstance(status.get("schema"), dict) else {}
        schema_summary = _schema_summary_from_status(status)
        add("compiled_schema", "compiled_schema", schema_summary)
        add(
            "ontology_types",
            "ontology_types",
            {
                "entity_types_count": len(schema.get("entity_types") or []),
                "relation_types_count": len(schema.get("relation_types") or []),
            },
        )
        try:
            stats = await query.get_kb_statistics(
                tenant_id, {"knowledge_base_id": kb_id}
            ) or {}
        except Exception:  # noqa: BLE001
            stats = {"ontology_degraded": True}
        add(
            "ontology_graph",
            "ontology_graph",
            {
                "node_count": int(stats.get("ontology_instance_count") or 0),
                "relation_count": int(stats.get("ontology_relation_count") or 0),
                "source_file_count": int(stats.get("source_file_count") or 0),
                "degraded": bool(stats.get("ontology_degraded", False)),
            },
            display_name=_ASSET_DISPLAY_NAMES["ontology_graph"],
        )
        if kb_type == "jonex_logic":
            rules = rules_service or _make_rules_service()
            try:
                report = await _rule_report(tenant_id, kb_id, rules)
            except Exception:  # noqa: BLE001
                report = {"items": [], "summary": {"error": 0, "warning": 0, "pass": 0, "total": 0}}
            add("review_rules", "review_rules", report["summary"])
    else:
        parse = parse_service or _make_parse_service()
        counts = await _wiki_counts(tenant_id, kb_id, parse)
        add("wiki_index", "wiki_index", counts)
        try:
            graph_summary = await parse.get_graph_summary(
                tenant_id, {"knowledge_base_id": kb_id}
            ) or {}
        except Exception:  # noqa: BLE001
            graph_summary = {}
        add(
            "wiki_graph",
            "wiki_graph",
            {
                "node_count": int(
                    graph_summary.get("entities_count")
                    or graph_summary.get("node_count")
                    or 0
                ),
                "relation_count": int(
                    graph_summary.get("relations_count")
                    or graph_summary.get("relationships_count")
                    or 0
                ),
            },
        )
        wiki_pages = await _load_wiki_pages(tenant_id, kb_id, kb_type, parse)
        for page in wiki_pages:
            assets.append(
                _asset_shell(
                    asset_id=page["asset_id"],
                    kind="wiki_page",
                    space_id=space_id,
                    kb_id=kb_id,
                    kb_type=kb_type,
                    display_name=str(page.get("title") or page.get("stem") or "Wiki Page"),
                    summary=_wiki_page_summary(page),
                )
            )
    assets.sort(key=lambda item: item["id"])
    return assets, wiki_pages


def _make_ontology_compiler():
    from .ontology_compiler import OntologyCompiler

    return OntologyCompiler()


def _make_ontology_query():
    from .ontology_query_service import OntologyQueryService

    return OntologyQueryService()


def _make_rules_service():
    from .ontology_reasoning.rule_service import RuleService

    return RuleService()


def _make_parse_service():
    from .parse_result_service import ParseResultService

    return ParseResultService()


async def list_compile_assets(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, _key_id, space_id, kb_id, _grants = (
        await service._require_kb_only_action_scope(
            request,
            data,
            action="open_api_list_compile_assets",
            permission="knowledge.result_read",
        )
    )
    kb_type = await get_kb_type(tenant_id, kb_id)
    if kb_type not in _KINDS_BY_KB_TYPE:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_asset_kind_unsupported",
                "该知识库类型不支持此编译资产 kind",
            )
        )
    kind_filter = _parse_kind_filter(data.get("kind"), kb_type)
    page_size = _clamp_int(data.get("page_size"), default=20, low=1, high=100)
    cursor = str(data.get("cursor") or "").strip()
    if cursor:
        runtime._cursor_decode(cursor)

    assets, _pages = await _build_list_assets(
        tenant_id=tenant_id,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
    )
    if kind_filter:
        assets = [item for item in assets if item["kind"] == kind_filter]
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
        "knowledge_base_id": kb_id,
        "kb_type": kb_type,
        "items": page,
        "next_cursor": next_cursor,
        "total": total,
    }


def _resolve_fixed_kind(asset_id: str, kb_type: str) -> str:
    kind = _FIXED_ASSET_KINDS.get(asset_id)
    if kind is None or kind not in _KINDS_BY_KB_TYPE.get(kb_type, ()):
        raise ResourceNotFoundError(
            message=_err("err.open_api.compile_asset_not_found", "编译资产不存在")
        )
    return kind


async def _compiled_schema_payload(
    tenant_id: str, kb_id: str,  data: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    compiler = _make_ontology_compiler()
    status = await compiler.get_kb_schema_status(tenant_id, kb_id) or {}
    schema_raw = status.get("schema") if isinstance(status.get("schema"), dict) else {}
    schema = _redact(schema_raw, _SCHEMA_INTERNAL_KEYS)
    section = _validate_section(data.get("section"))
    meta = {
        "freshness": status.get("freshness"),
        "schema_version": status.get("schema_version"),
        "source_type": status.get("source_type"),
        "source_version": status.get("source_version"),
        "compiled_at": status.get("compiled_at"),
        "edited_at": status.get("edited_at"),
        "stale_doc_types": status.get("stale_doc_types") or [],
        "counts": _schema_counts(schema_raw),
    }
    summary = _schema_summary_from_status(status)
    if section == "all":
        payload = {
            "kind": "compiled_schema",
            "section": "all",
            **meta,
            "schema": schema,
        }
        return payload, summary
    values = schema.get(section)
    if isinstance(values, list):
        page_size = _clamp_int(data.get("page_size"), default=100, low=1, high=500)
        cursor = str(data.get("cursor") or "").strip()
        if section in ("entity_types", "relation_types"):
            key_name = "name"
            ordered = sorted(
                values,
                key=lambda item: str(item.get(key_name) or "")
                if isinstance(item, dict) else str(item),
            )
            page, next_cursor = _paged_cursor_values(
                ordered,
                page_size=page_size,
                cursor=cursor,
                key_of=lambda item: str(item.get("name") or "")
                if isinstance(item, dict) else str(item),
            )
        else:
            wrapped = [
                {"__cursor__": f"{index:08d}", "value": item}
                for index, item in enumerate(values)
            ]
            page, next_cursor = _paged_cursor_values(
                wrapped,
                page_size=page_size,
                cursor=cursor,
                key_of=lambda item: item["__cursor__"],
            )
            page = [item["value"] for item in page]
        payload = {
            "kind": "compiled_schema",
            "section": section,
            **meta,
            "items": page,
            "total": len(values),
            "next_cursor": next_cursor,
        }
        return payload, summary
    if isinstance(values, dict):
        payload = {
            "kind": "compiled_schema",
            "section": section,
            **meta,
            "value": values,
        }
        return payload, summary
    payload = {
        "kind": "compiled_schema",
        "section": section,
        **meta,
        "items": [],
        "total": 0,
        "next_cursor": None,
    }
    return payload, summary


async def _ontology_types_payload(
    tenant_id: str, kb_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    query = _make_ontology_query()
    entities = await query.list_entity_types(
        tenant_id, {"knowledge_base_id": kb_id}
    ) or {}
    relations = await query.list_relation_types(
        tenant_id, {"knowledge_base_id": kb_id}
    ) or {}
    entity_items = [
        {k: v for k, v in item.items() if k in _PUBLIC_ENTITY_TYPE_KEYS}
        for item in (entities.get("items") or []) if isinstance(item, dict)
    ]
    relation_items = [
        {k: v for k, v in item.items() if k in _PUBLIC_RELATION_TYPE_KEYS}
        for item in (relations.get("items") or []) if isinstance(item, dict)
    ]
    entity_items = _redact(entity_items, _SCHEMA_INTERNAL_KEYS)
    relation_items = _redact(relation_items, _SCHEMA_INTERNAL_KEYS)
    payload = {
        "kind": "ontology_types",
        "entity_types": {
            "items": entity_items,
            "total": int(entities.get("total") or len(entity_items)),
            "degraded": bool(entities.get("degraded", False)),
        },
        "relation_types": {
            "items": relation_items,
            "total": int(relations.get("total") or len(relation_items)),
            "degraded": bool(relations.get("degraded", False)),
        },
    }
    summary = {
        "entity_types_count": len(entity_items),
        "relation_types_count": len(relation_items),
        "degraded": bool(
            entities.get("degraded", False) or relations.get("degraded", False)
        ),
    }
    return payload, summary


def _public_graph_node(node: Any, whitelist: frozenset[str]) -> dict[str, Any]:
    if not isinstance(node, dict):
        return {}
    return _redact({k: v for k, v in node.items() if k in whitelist})


def _public_graph_edge(edge: Any, whitelist: frozenset[str]) -> dict[str, Any]:
    if not isinstance(edge, dict):
        return {}
    return _redact({k: v for k, v in edge.items() if k in whitelist})


async def _ontology_graph_payload(
    tenant_id: str, kb_id: str, data: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    limit = _clamp_int(data.get("limit"), default=200, low=1, high=1000)
    query = _make_ontology_query()
    result = await query.get_kb_graph(
        tenant_id, {"knowledge_base_id": kb_id, "limit": limit}
    ) or {}
    nodes = [
        _public_graph_node(node, _PUBLIC_GRAPH_NODE_KEYS)
        for node in (result.get("nodes") or [])
    ]
    edges = [
        _public_graph_edge(edge, _PUBLIC_GRAPH_EDGE_KEYS)
        for edge in (result.get("edges") or [])
    ]
    payload = {
        "kind": "ontology_graph",
        "nodes": nodes,
        "edges": edges,
        "total_nodes": int(result.get("total_nodes") or len(nodes)),
        "total_relations": int(result.get("total_relations") or len(edges)),
        "type_counts": result.get("type_counts") or {},
        "returned_nodes": len(nodes),
        "returned_edges": len(edges),
        "truncated": bool(result.get("truncated", False)),
        "limit": int(result.get("limit") or limit),
        "degraded": bool(result.get("degraded", False)),
    }
    summary = {
        "node_count": payload["total_nodes"],
        "relation_count": payload["total_relations"],
        "degraded": payload["degraded"],
    }
    return payload, summary


async def _review_rules_payload(
    tenant_id: str, kb_id: str, data: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    report = await _rule_report(tenant_id, kb_id, _make_rules_service())
    items = report["items"]
    total = len(items)
    page_size = _clamp_int(data.get("page_size"), default=20, low=1, high=100)
    cursor = str(data.get("cursor") or "").strip()
    if cursor:
        runtime._cursor_decode(cursor)
    page, next_cursor = _paged_cursor_values(
        items,
        page_size=page_size,
        cursor=cursor,
        key_of=lambda item: str(item.get("rule_key") or ""),
    )
    payload = {
        "kind": "review_rules",
        "summary": report["summary"],
        "items": page,
        "total": total,
        "next_cursor": next_cursor,
    }
    return payload, report["summary"]


async def _wiki_index_payload(
    tenant_id: str, kb_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    parse = _make_parse_service()
    counts = await _wiki_counts(tenant_id, kb_id, parse)
    payload = {"kind": "wiki_index", "counts": counts}
    return payload, counts


async def _wiki_graph_payload(
    tenant_id: str, kb_id: str, data: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    limit = _clamp_int(data.get("limit"), default=200, low=1, high=1000)
    parse = _make_parse_service()
    result = await parse.get_graph(
        tenant_id, {"knowledge_base_id": kb_id, "limit": limit}
    ) or {}
    raw_nodes = result.get("nodes") or result.get("entities") or []
    raw_edges = result.get("edges") or result.get("relationships") or []
    nodes = [
        _public_graph_node(node, _PUBLIC_WIKI_NODE_KEYS) for node in raw_nodes
    ]
    edges = [
        _public_graph_edge(edge, _PUBLIC_WIKI_EDGE_KEYS) for edge in raw_edges
    ]
    payload = {
        "kind": "wiki_graph",
        "nodes": nodes,
        "edges": edges,
        "returned_nodes": len(nodes),
        "returned_edges": len(edges),
        "limit": limit,
        "truncated": len(nodes) >= limit,
    }
    summary = {
        "node_count": len(nodes),
        "relation_count": len(edges),
    }
    return payload, summary


async def _wiki_page_payload(
    tenant_id: str, kb_id: str, kb_type: str, asset_id: str, data: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    parse = _make_parse_service()
    pages = await _load_wiki_pages(tenant_id, kb_id, kb_type, parse)
    entry = next((page for page in pages if page["asset_id"] == asset_id), None)
    if entry is None:
        raise ResourceNotFoundError(
            message=_err("err.open_api.compile_asset_not_found", "编译资产不存在")
        )
    page = await parse.get_wiki_page(
        tenant_id, kb_id, entry["path"], actor=""
    ) or {}
    content = str(page.get("content") or "")
    offset = _clamp_int(
        data.get("content_offset"), default=0, low=0, high=10_000_000
    )
    limit = _clamp_int(
        data.get("content_limit"), default=50_000, low=1, high=200_000
    )
    chunk = content[offset:offset + limit]
    public_page = {
        key: _redact(page[key], _INTERNAL_KEYS)
        for key in _PUBLIC_WIKI_PAGE_KEYS
        if key in page and key != "content"
    }
    if "images" in page:
        public_page["images"] = [
            {k: v for k, v in image.items() if k in _PUBLIC_IMAGE_KEYS}
            for image in (page.get("images") or [])
            if isinstance(image, dict)
        ]
    if "references" in page:
        public_page["references"] = [
            {k: v for k, v in ref.items() if k in _PUBLIC_REFERENCE_KEYS}
            for ref in (page.get("references") or [])
            if isinstance(ref, dict)
        ]
    payload = {
        "kind": "wiki_page",
        "page": public_page,
        "path": entry["path"],
        "section": entry["section"],
        "title": str(page.get("title") or entry["title"]),
        "content": chunk,
        "content_offset": offset,
        "content_length": len(content),
        "returned_chars": len(chunk),
        "content_truncated": offset + len(chunk) < len(content),
    }
    summary = _wiki_page_summary(entry)
    return payload, summary


async def get_compile_asset(
    service, request: CapabilityRequest, data: dict[str, Any]
) -> dict[str, Any]:
    tenant_id, _key_id, space_id, kb_id, _grants = (
        await service._require_kb_only_action_scope(
            request,
            data,
            action="open_api_get_compile_asset",
            permission="knowledge.result_read",
        )
    )
    asset_id = validate_resource_id(data.get("asset_id"), field="asset_id")
    kb_type = await get_kb_type(tenant_id, kb_id)
    if kb_type not in _KINDS_BY_KB_TYPE:
        raise InvalidParameterError(
            message=_err(
                "err.open_api.compile_asset_kind_unsupported",
                "该知识库类型不支持此编译资产 kind",
            )
        )
    if asset_id in _FIXED_ASSET_KINDS:
        kind = _resolve_fixed_kind(asset_id, kb_type)
        if kind == "compiled_schema":
            payload, summary = await _compiled_schema_payload(tenant_id, kb_id, data)
        elif kind == "ontology_types":
            payload, summary = await _ontology_types_payload(tenant_id, kb_id)
        elif kind == "ontology_graph":
            payload, summary = await _ontology_graph_payload(tenant_id, kb_id, data)
        elif kind == "review_rules":
            payload, summary = await _review_rules_payload(tenant_id, kb_id, data)
        elif kind == "wiki_index":
            payload, summary = await _wiki_index_payload(tenant_id, kb_id)
        elif kind == "wiki_graph":
            payload, summary = await _wiki_graph_payload(tenant_id, kb_id, data)
        else:  # pragma: no cover - 静态枚举已穷举
            raise ResourceNotFoundError(
                message=_err("err.open_api.compile_asset_not_found", "编译资产不存在")
            )
        display_name = _ASSET_DISPLAY_NAMES[kind]
    elif kb_type in ("openkb", "jonex_wiki") and asset_id.startswith("wiki_page_"):
        kind = "wiki_page"
        payload, summary = await _wiki_page_payload(
            tenant_id, kb_id, kb_type, asset_id, data
        )
        display_name = str(summary.get("title") or "Wiki Page")
    else:
        raise ResourceNotFoundError(
            message=_err("err.open_api.compile_asset_not_found", "编译资产不存在")
        )
    shell = _asset_shell(
        asset_id=asset_id,
        kind=kind,
        space_id=space_id,
        kb_id=kb_id,
        kb_type=kb_type,
        display_name=display_name,
        summary=summary,
        status="degraded" if payload.get("degraded") else "available",
    )
    return {**shell, "payload": payload}
