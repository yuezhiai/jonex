#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""本体定义层服务（对象 / 属性 / 关系 / 约束）。

权威数据在 4 张定义表；所有写操作在同一事务内做校验、级联与 KB 级 compiled
schema 投影，提交后失效缓存。父类 / 父属性仅读写对象 / 属性自身列，不读写
ontology_axioms；继承计算与运行时口径一致（父字段 + 生效公理并集）。
"""
from __future__ import annotations

import logging
import re
import uuid
from collections import defaultdict, deque
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Optional

from jonex_core.common.database import get_db_session
from jonex_core.common.exceptions import (
    InvalidParameterError,
    OperationNotSupportedError,
    ResourceConflictError,
    ResourceNotFoundError,
)
from jonex_core.common.i18n import translate
from jonex_core.common.tenant import require_tenant

from ..models.ontology_definition import (
    ATTRIBUTE_DATA_TYPES,
    ATTRIBUTE_TYPE_ENUM,
    ATTRIBUTE_TYPE_STRING,
    ATTRIBUTE_TYPE_TEXT,
    CONSTRAINT_TARGET_ATTRIBUTE,
    CONSTRAINT_TARGET_OBJECT,
    CONSTRAINT_TARGET_RELATION,
    CONSTRAINT_TYPE_CARDINALITY,
    CONSTRAINT_TYPE_CUSTOM,
    CONSTRAINT_TYPE_ENUM,
    CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE,
    CONSTRAINT_TYPE_RELATION_VALIDITY,
    CONSTRAINT_TYPE_REQUIRED,
    CONSTRAINT_TYPE_UNIQUE,
    CONSTRAINT_TYPE_VALUE_RANGE,
    DEFINITION_STATUS_ACTIVE,
    DEFINITION_STATUS_INACTIVE,
    OBJECT_CATEGORY_ACTION,
    OBJECT_CATEGORY_ENTITY,
    OBJECT_CATEGORY_SKILL,
    RELATION_CARDINALITIES,
    OntologyAttributeDef,
    OntologyConstraintDef,
    OntologyObjectDef,
    OntologyRelationDef,
)
from ..repository.knowledge_info_repository import KnowledgeInfoRepository
from ..repository.ontology_definition_repository import (
    OntologyAttributeDefRepository,
    OntologyConstraintDefRepository,
    OntologyDefinitionAuxRepository,
    OntologyObjectDefRepository,
    OntologyRelationDefRepository,
    acquire_definition_lock,
)
from .ontology_compiler import OntologyCompiler
from .ontology_definition_compiler import (
    COPYABLE_CONSTRAINT_TYPES,
    OntologyDefinitionCompiler,
    normalize_constraint_target_type,
    normalize_constraint_type,
)
from .ontology_definition_seed import (
    abstract_schema_managed,
    ensure_definitions_seeded,
)

logger = logging.getLogger(__name__)

DESCENDANT_DERIVED_DESCRIPTION = "由对象父类 / 父属性设置派生（仅展示，不落公理表）"
BUILTIN_OBJECT_IMMUTABLE_MSG = "内置对象字段不可修改或删除"
BUILTIN_ATTRIBUTE_IMMUTABLE_MSG = "内置属性不可修改或删除"

_CARDINALITY_ALIASES = {
    "一对一": "one_to_one",
    "一对多": "one_to_many",
    "多对一": "many_to_one",
    "多对多": "many_to_many",
    "自定义": "custom",
    "one_to_one": "one_to_one",
    "one_to_many": "one_to_many",
    "many_to_one": "many_to_one",
    "many_to_many": "many_to_many",
    "custom": "custom",
}

_MANCHESTER_KEYWORDS = frozenset({
    "class", "objectproperty", "dataproperty", "subclassof", "equivalentto",
    "disjointwith", "subpropertyof", "characteristics", "range", "transitive",
    "symmetric", "functional", "inversefunctional", "reflexive", "irreflexive",
    "asymmetric", "o", "and", "or", "not", "some", "only", "value", "min",
    "max", "exactly", "that", "self",
})


# ── 异常工厂 ────────────────────────────────────────────────────────────────


def _invalid(
    message: str,
    details: Optional[dict] = None,
    key: str = "err.ontology.invalid_definition",
    params: Optional[dict] = None,
) -> InvalidParameterError:
    return InvalidParameterError(
        message=translate(key, params=params, fallback=message), details=details,
    )


def _conflict(
    message: str,
    details: Optional[dict] = None,
    key: str = "err.ontology.definition_conflict",
    params: Optional[dict] = None,
) -> ResourceConflictError:
    return ResourceConflictError(
        message=translate(key, params=params, fallback=message), details=details,
    )


def _not_found(entity: str, identifier: str, details: Optional[dict] = None) -> ResourceNotFoundError:
    return ResourceNotFoundError(
        message=translate(
            "err.common.resource_not_found",
            params={"entity": entity, "id": str(identifier)},
            fallback=f"{entity} 不存在: {identifier}",
        ),
        details=details or {"entity": entity, "id": str(identifier)},
    )


def _unsupported(message: str, details: Optional[dict] = None) -> OperationNotSupportedError:
    return OperationNotSupportedError(
        message=translate(
            "err.ontology.definition_unsupported", fallback=message,
        ),
        details=details,
    )


def _abstract_conflict(knowledge_base_id: str) -> ResourceConflictError:
    return ResourceConflictError(
        message=translate(
            "err.ontology.kb_level_managed_by_abstract",
            fallback="该知识库已启用抽象 schema，知识库级 schema 不可再直接保存；请到抽象 schema 编辑器中修改",
        ),
        details={
            "knowledge_base_id": knowledge_base_id,
            "reason": "abstract_schema_active",
        },
    )


# ── 基础校验工具 ────────────────────────────────────────────────────────────


def _clean(value) -> str:
    return str(value).strip() if value is not None else ""


def _require_text(value, field_name: str, *, max_len: int = 128) -> str:
    if not isinstance(value, str):
        raise _invalid(
            f"{field_name} 必须是非空字符串",
            details={"field": field_name, "reason": "required"},
        )
    text = value.strip()
    if not text:
        raise _invalid(
            f"{field_name} 不能为空",
            details={"field": field_name, "reason": "required"},
        )
    if len(text) > max_len:
        raise _invalid(
            f"{field_name} 不能超过 {max_len} 个字符",
            details={"field": field_name, "reason": "too_long", "max": max_len},
        )
    return text


def _require_code(value, field_name: str) -> str:
    text = _require_text(value, field_name, max_len=128)
    if "." in text:
        raise _invalid(
            f"{field_name} 不能包含 '.'",
            details={"field": field_name, "reason": "invalid_code"},
        )
    return text


def _optional_text(value, field_name: str, *, max_len: Optional[int] = None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        value = str(value)
    text = value.strip()
    if max_len is not None and len(text) > max_len:
        raise _invalid(
            f"{field_name} 不能超过 {max_len} 个字符",
            details={"field": field_name, "reason": "too_long", "max": max_len},
        )
    return text


def _bool_value(value, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1"):
            return True
        if lowered in ("false", "0"):
            return False
    raise _invalid(
        f"{field_name} 必须是布尔值",
        details={"field": field_name, "reason": "invalid_boolean"},
    )


def _int_value(value, field_name: str) -> int:
    if isinstance(value, bool):
        raise _invalid(
            f"{field_name} 必须是整数",
            details={"field": field_name, "reason": "invalid_integer"},
        )
    try:
        return int(value)
    except (TypeError, ValueError):
        raise _invalid(
            f"{field_name} 必须是整数",
            details={"field": field_name, "reason": "invalid_integer"},
        )


def _dedupe_strings(items: Iterable) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items or []:
        value = _clean(item)
        if not value:
            continue
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def _string_list(value, field_name: str, *, allow_empty: bool = True) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, (list, tuple)):
        raise _invalid(
            f"{field_name} 必须是字符串数组",
            details={"field": field_name, "reason": "invalid_list"},
        )
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise _invalid(
                f"{field_name} 必须是字符串数组",
                details={"field": field_name, "reason": "invalid_list"},
            )
        result.append(item.strip())
    deduped = _dedupe_strings(result)
    if not allow_empty and not deduped:
        raise _invalid(
            f"{field_name} 不能为空",
            details={"field": field_name, "reason": "required"},
        )
    return deduped


def _object_alias_list(value) -> list[str]:
    """对象别名：字符串数组，去空白/大小写去重，单条 ≤128 字符、最多 50 个。"""
    aliases = _string_list(value, "aliases")
    if len(aliases) > 50:
        raise _invalid(
            "aliases 最多 50 个",
            details={"field": "aliases", "reason": "too_many", "max": 50},
        )
    for alias in aliases:
        if len(alias) > 128:
            raise _invalid(
                "aliases 单个别名不能超过 128 个字符",
                details={"field": "aliases", "reason": "too_long", "max": 128},
            )
    return aliases


def _normalize_status(value, field_name: str = "status", default: str = DEFINITION_STATUS_ACTIVE) -> str:
    if value is None:
        return default
    text = _clean(value).lower()
    if text not in (DEFINITION_STATUS_ACTIVE, DEFINITION_STATUS_INACTIVE):
        raise _invalid(
            f"{field_name} 只允许 active / inactive",
            details={"field": field_name, "reason": "invalid_status", "value": text},
        )
    return text


def _parse_enabled_filter(value) -> Optional[bool]:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("", "all"):
            return None
        if lowered in ("true", "1", "active", "enabled"):
            return True
        if lowered in ("false", "0", "inactive", "disabled"):
            return False
    raise _invalid("enabled 只允许 true / false", details={"field": "enabled"})


def _type_compatible(left: str, right: str) -> bool:
    if left == right:
        return True
    return {left, right} <= {ATTRIBUTE_TYPE_STRING, ATTRIBUTE_TYPE_TEXT}


def _split_attr_ref(ref: str) -> Optional[tuple[str, str]]:
    text = _clean(ref)
    if text.count(".") != 1:
        return None
    owner, attr = text.split(".", 1)
    owner, attr = owner.strip(), attr.strip()
    if not owner or not attr:
        return None
    return owner, attr


def _paginate(items: list, page, page_size) -> dict:
    if page is None and page_size is None:
        return {"items": items, "total": len(items)}
    page_num = _int_value(page if page is not None else 1, "page")
    size = _int_value(page_size if page_size is not None else 20, "page_size")
    if page_num < 1:
        raise _invalid("page 必须大于等于 1", details={"field": "page"})
    if size < 1:
        raise _invalid("page_size 必须大于等于 1", details={"field": "page_size"})
    start = (page_num - 1) * size
    return {
        "items": items[start:start + size],
        "total": len(items),
        "page": page_num,
        "page_size": size,
    }


# ── 公理 / 表达式辅助 ──────────────────────────────────────────────────────


def _quote_manchester(name: str) -> str:
    try:
        from .ontology_reasoning.axiom_expression import quote_manchester_name

        return quote_manchester_name(name)
    except Exception:  # noqa: BLE001 — 兜底最小引号规则
        text = str(name or "").strip()
        if re.match(r"^[\w-]+$", text, re.UNICODE) and text.lower() not in _MANCHESTER_KEYWORDS:
            return text
        escaped = text.replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"


def _render_axiom_expr(axiom: dict, attribute_types: Optional[dict] = None) -> str:
    try:
        from .ontology_reasoning.axiom_expression import render_axiom_expression

        return render_axiom_expression(axiom, attribute_types)
    except Exception:  # noqa: BLE001 — 渲染失败不阻断详情接口
        kind = str(axiom.get("kind") or "")
        subject = axiom.get("subject") or {}
        obj_ref = axiom.get("object") or {}
        subj_text = (
            f"{subject.get('owner')}.{subject.get('ref')}"
            if subject.get("kind") == "attribute" else str(subject.get("ref") or "")
        )
        obj_text = (
            f"{obj_ref.get('owner')}.{obj_ref.get('ref')}"
            if obj_ref.get("kind") == "attribute" else str(obj_ref.get("ref") or "")
        )
        if kind == "subClassOf":
            return f"Class: {_quote_manchester(subj_text)} SubClassOf: {_quote_manchester(obj_text)}"
        if kind == "subPropertyOf":
            prefix = "DataProperty" if subject.get("kind") == "attribute" else "ObjectProperty"
            return f"{prefix}: {_quote_manchester(subj_text)} SubPropertyOf: {_quote_manchester(obj_text)}"
        return f"{kind}: {subj_text} {obj_text}".strip()


def _return_manchester(name: str) -> str:
    """实体 / 关系名称的 Manchester 引号包裹。"""
    return _quote_manchester(name)


def _attribute_manchester(owner: str, attr: str) -> str:
    text = f"{owner}.{attr}".replace("\\", "\\\\").replace("'", "\\'")
    return f"'{text}'"


def _derived_axiom(kind: str, subject: dict, obj_ref: dict, expression: str) -> dict:
    return {
        "axiom_key": None,
        "kind": kind,
        "subject": subject,
        "object": obj_ref,
        "chain": [],
        "facets": [],
        "expression": expression,
        "description": DESCENDANT_DERIVED_DESCRIPTION,
        "status": "active",
        "derived": True,
        "readonly": True,
        "source": "parent_definition",
    }


def _axiom_refs(axiom: dict) -> list[tuple[str, str, str]]:
    """递归收集公理里的资源引用 (kind, ref_lower, owner_lower)。"""
    refs: list[tuple[str, str, str]] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            kind = _clean(node.get("kind")).lower()
            if kind in ("entity", "relation", "attribute"):
                value = node.get("ref") or node.get("id") or node.get("name")
                if value:
                    refs.append((
                        kind,
                        _clean(value).lower(),
                        _clean(node.get("owner")).lower(),
                    ))
            for val in node.values():
                if isinstance(val, (dict, list)):
                    walk(val)
        elif isinstance(node, (list, tuple)):
            for val in node:
                walk(val)

    for key in ("subject", "object", "chain", "facets"):
        walk(axiom.get(key))
    # facets 契约是 {kind: facetName, value: ...}，kind 不是资源类型，不会误收。
    return refs


def _axiom_row_to_dict(row) -> dict:
    return {
        "axiom_key": row.axiom_key,
        "kind": row.kind,
        "subject": row.subject or {},
        "object": row.object_ref,
        "chain": row.chain or [],
        "facets": row.facets or [],
        "status": (
            "active" if str(row.status or "").strip().lower() == "active" else "inactive"
        ),
        "source": row.source,
        "origin": row.origin,
        "module": row.module,
        "content_revision": row.content_revision or 0,
        "content_hash": row.content_hash,
        "description": row.description,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _rule_refs(rule) -> tuple[set[str], set[str]]:
    """从规则 AST / structured_rule 中提取引用的类型编码与关系编码（小写）。"""
    type_codes: set[str] = set()
    relation_codes: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            kind = _clean(node.get("kind")).lower()
            if kind in ("type", "entity", "entity_type", "class", "is_a"):
                for key in ("cls", "type", "class", "entity_type", "class_code"):
                    value = node.get(key)
                    if isinstance(value, str) and value.strip():
                        # 类型编码可以是 "Type"/"Class" 等与 AST kind 同名的合法名称，
                        # 不能拿业务编码去和节点 kind 比较。
                        type_codes.add(value.strip().lower())
                        break
            elif kind in ("rel", "relation", "edge", "object_relation", "predicate"):
                for key in ("p", "relation", "predicate", "relation_code", "rel"):
                    value = node.get(key)
                    if isinstance(value, str) and value.strip():
                        relation_codes.add(value.strip().lower())
                        break
            for val in node.values():
                if isinstance(val, (dict, list)):
                    walk(val)
        elif isinstance(node, (list, tuple)):
            for val in node:
                walk(val)

    premises = getattr(rule, "premises", None)
    conclusion = getattr(rule, "conclusion", None)
    walk(premises or [])
    walk(conclusion or {})
    structured = getattr(rule, "structured_rule", None)
    if isinstance(structured, dict):
        walk(structured)
    return type_codes, relation_codes


# ── 定义索引（对象 / 属性 / 关系） ──────────────────────────────────────────


class _DefinitionIndex:
    def __init__(self, objects, attributes, relations):
        self.objects = list(objects or [])
        self.attributes = list(attributes or [])
        self.relations = list(relations or [])
        self.by_code = {o.code.lower(): o for o in self.objects}
        self.obj_by_id = {o.id: o for o in self.objects}
        self.alias: dict[str, str] = {}
        alias_conflicts: set[str] = set()
        for obj in self.objects:
            for alias in (obj.extras or {}).get("aliases") or []:
                key = _clean(alias).lower()
                if not key or key in self.by_code:
                    continue
                if key in self.alias and self.alias[key] != obj.code:
                    alias_conflicts.add(key)
                else:
                    self.alias[key] = obj.code
        for key in alias_conflicts:
            self.alias.pop(key, None)

        self.attrs_by_obj: dict[str, list] = defaultdict(list)
        self.attr_by_ref: dict[str, OntologyAttributeDef] = {}
        for attr in self.attributes:
            owner = self.obj_by_id.get(attr.object_id)
            if not owner:
                continue
            self.attrs_by_obj[owner.id].append(attr)
            self.attr_by_ref[f"{owner.code}.{attr.code}".lower()] = attr
        for attr_list in self.attrs_by_obj.values():
            attr_list.sort(key=lambda a: (int(a.sort_order or 0), a.code.lower()))
        self.rel_by_code = {r.code.lower(): r for r in self.relations}

    def resolve_entity_code(self, ref) -> Optional[str]:
        raw = _clean(ref)
        if not raw:
            return None
        obj = self.by_code.get(raw.lower())
        if obj is not None:
            return obj.code
        return self.alias.get(raw.lower())

    def resolve_entity(self, ref) -> Optional[OntologyObjectDef]:
        code = self.resolve_entity_code(ref)
        return self.by_code.get(code.lower()) if code else None

    def resolve_relation(self, ref) -> Optional[OntologyRelationDef]:
        raw = _clean(ref)
        if not raw:
            return None
        return self.rel_by_code.get(raw.lower())

    def attrs_of(self, obj) -> list:
        return self.attrs_by_obj.get(obj.id, [])

    def owner_of(self, attr) -> Optional[OntologyObjectDef]:
        return self.obj_by_id.get(attr.object_id)

    def resolve_attr_ref(self, ref) -> Optional[OntologyAttributeDef]:
        text = _clean(ref)
        if not text:
            return None
        found = self.attr_by_ref.get(text.lower())
        if found is not None:
            return found
        parts = _split_attr_ref(text)
        if not parts:
            return None
        owner_code = self.resolve_entity_code(parts[0])
        if not owner_code:
            return None
        return self.attr_by_ref.get(f"{owner_code}.{parts[1]}".lower())

    def resolve_attr_dict(self, ref: dict) -> Optional[OntologyAttributeDef]:
        if not isinstance(ref, dict):
            return None
        owner_code = self.resolve_entity_code(ref.get("owner"))
        attr_code = _clean(ref.get("ref") or ref.get("id") or ref.get("name"))
        if not owner_code or not attr_code:
            return None
        return self.attr_by_ref.get(f"{owner_code}.{attr_code}".lower())

    def attribute_types(self) -> dict:
        result: dict = {}
        for attr in self.attributes:
            owner = self.owner_of(attr)
            if not owner:
                continue
            data_type = attr.data_type or "string"
            result[(owner.code.lower(), attr.code.lower())] = data_type
            result[(owner.code, attr.code)] = data_type
            result[f"{owner.code.lower()}.{attr.code.lower()}"] = data_type
            result[f"{owner.code}.{attr.code}"] = data_type
        return result


# ── 层级计算 ────────────────────────────────────────────────────────────────


def _class_parent_edges(
    index: _DefinitionIndex,
    active_axioms: list[dict],
    parent_override: Optional[dict[str, list[str]]] = None,
    extra_objects: Optional[dict[str, list[str]]] = None,
) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = defaultdict(set)
    override = parent_override or {}
    for obj in index.objects:
        # 对象定义不再保存父类字段；类层级只来自启用的公理（以及显式 override）。
        refs = override.get(obj.code.lower(), [])
        for ref in refs or []:
            parent_code = index.resolve_entity_code(ref)
            if parent_code and parent_code.lower() != obj.code.lower():
                edges[obj.code].add(parent_code)
    for code, refs in (extra_objects or {}).items():
        edges.setdefault(code, set())
        for ref in refs or []:
            parent_code = index.resolve_entity_code(ref)
            if parent_code and parent_code.lower() != code.lower():
                edges[code].add(parent_code)
    for axiom in active_axioms:
        kind = _clean(axiom.get("kind"))
        if kind not in ("subClassOf", "equivalentClass"):
            continue
        subject = axiom.get("subject") or {}
        obj_ref = axiom.get("object") or {}
        if _clean(subject.get("kind") or "entity").lower() != "entity":
            continue
        if _clean(obj_ref.get("kind") or "entity").lower() != "entity":
            continue
        child = index.resolve_entity_code(subject.get("ref"))
        parent = index.resolve_entity_code(obj_ref.get("ref"))
        if not child or not parent or child.lower() == parent.lower():
            continue
        edges[child].add(parent)
        if kind == "equivalentClass":
            edges[parent].add(child)
    return edges


def _attribute_parent_edges(
    index: _DefinitionIndex,
    active_axioms: list[dict],
) -> dict[tuple[str, str], set[tuple[str, str]]]:
    edges: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    for attr in index.attributes:
        owner = index.owner_of(attr)
        if not owner:
            continue
        child = (owner.code, attr.code)
        for ref in attr.parent_attributes or []:
            parent_attr = index.resolve_attr_ref(ref)
            if not parent_attr:
                continue
            parent_owner = index.owner_of(parent_attr)
            if not parent_owner:
                continue
            parent = (parent_owner.code, parent_attr.code)
            if parent != child:
                edges[child].add(parent)
    for axiom in active_axioms:
        if _clean(axiom.get("kind")) != "subPropertyOf":
            continue
        subject = axiom.get("subject") or {}
        obj_ref = axiom.get("object") or {}
        if _clean(subject.get("kind")).lower() != "attribute":
            continue
        if _clean(obj_ref.get("kind")).lower() != "attribute":
            continue
        child_attr = index.resolve_attr_dict(subject)
        parent_attr = index.resolve_attr_dict(obj_ref)
        if not child_attr or not parent_attr:
            continue
        child_owner = index.owner_of(child_attr)
        parent_owner = index.owner_of(parent_attr)
        if not child_owner or not parent_owner:
            continue
        child = (child_owner.code, child_attr.code)
        parent = (parent_owner.code, parent_attr.code)
        if child != parent:
            edges[child].add(parent)
    return edges


def _ancestor_depths(edges: dict) -> dict:
    result: dict = {}
    nodes = set(edges) | {p for parents in edges.values() for p in parents}
    for node in nodes:
        depth: dict = {}
        queue: deque = deque([(p, 1) for p in edges.get(node, set())])
        while queue:
            current, level = queue.popleft()
            if current in depth and depth[current] <= level:
                continue
            depth[current] = level
            for parent in edges.get(current, set()):
                queue.append((parent, level + 1))
        result[node] = depth
    return result


def _ancestors_ordered(edges: dict, code: str) -> list[str]:
    depth = _ancestor_depths(edges).get(code, {})
    return [
        name for name, _ in sorted(
            depth.items(), key=lambda item: (item[1], str(item[0]).lower()),
        )
    ]


def _find_cycle(edges: dict) -> Optional[list]:
    """返回任一环路径（含重复起点），无环返回 None。"""
    state: dict = {}

    def visit(node, path: list) -> Optional[list]:
        state[node] = 1
        path.append(node)
        for parent in sorted(edges.get(node, set()), key=str):
            if state.get(parent) == 1:
                idx = path.index(parent)
                return path[idx:] + [parent]
            if parent not in state:
                found = visit(parent, path)
                if found:
                    return found
        path.pop()
        state[node] = 2
        return None

    for node in sorted(set(edges), key=str):
        if node not in state:
            found = visit(node, [])
            if found:
                return found
    return None


def _attr_descendants(
    edges: dict, source: tuple[str, str],
) -> set[tuple[str, str]]:
    children: dict = defaultdict(set)
    for child, parents in edges.items():
        for parent in parents:
            children[parent].add(child)
    seen: set[tuple[str, str]] = {source}
    stack = [source]
    while stack:
        current = stack.pop()
        for child in children.get(current, set()):
            if child not in seen:
                seen.add(child)
                stack.append(child)
    return seen


def _inherited_attributes(
    index: _DefinitionIndex,
    obj: OntologyObjectDef,
    ancestors: list[str],
    own_attrs: list,
) -> tuple[list[dict], list[dict]]:
    own_codes = {a.code.lower() for a in own_attrs}
    candidates: dict[str, list[tuple[str, OntologyAttributeDef]]] = {}
    for ancestor_code in ancestors:
        ancestor_obj = index.by_code.get(ancestor_code.lower())
        if not ancestor_obj:
            continue
        for attr in index.attrs_of(ancestor_obj):
            if attr.code.lower() in own_codes:
                continue
            candidates.setdefault(attr.code.lower(), []).append(
                (ancestor_obj.code, attr),
            )

    inherited: list[dict] = []
    conflicts: list[dict] = []
    for lower_key, items in candidates.items():
        types = [a.data_type or "string" for _, a in items]
        incompatible = any(
            not _type_compatible(types[i], types[j])
            for i in range(len(types))
            for j in range(i + 1, len(types))
        )
        if incompatible:
            conflicts.append({
                "code": items[0][1].code,
                "sources": [
                    {"object_code": code, "data_type": attr.data_type}
                    for code, attr in items
                ],
                "reason": "type_incompatible",
            })
        ancestor_code, source_attr = items[0]
        item = source_attr.to_dict()
        item["source"] = "inherited"
        item["inherited_from"] = ancestor_code
        item["readonly"] = True
        item["source_attribute_ref"] = f"{ancestor_code}.{source_attr.code}"
        inherited.append(item)
    return inherited, conflicts


def _copyable_constraint_type(constraint: OntologyConstraintDef) -> Optional[str]:
    normalized = normalize_constraint_type(constraint.constraint_type)
    if normalized is None or normalized not in COPYABLE_CONSTRAINT_TYPES:
        return None
    return normalized


def _strip_descendant_suffix(name: str) -> str:
    return str(name or "").split("@", 1)[0]


# ── 序列化辅助 ──────────────────────────────────────────────────────────────


def _decorate_attr(attr: OntologyAttributeDef, *, source: str = "self",
                   inherited_from: Optional[str] = None,
                   readonly: bool = False,
                   source_attribute_ref: Optional[str] = None) -> dict:
    item = attr.to_dict()
    item["source"] = source
    item["inherited_from"] = inherited_from
    item["readonly"] = readonly
    if source_attribute_ref is not None:
        item["source_attribute_ref"] = source_attribute_ref
    return item


def _object_item(index: _DefinitionIndex, obj: OntologyObjectDef,
                 *, include_attributes: bool = True) -> dict:
    own_attrs = index.attrs_of(obj)
    item = obj.to_dict()
    item["attribute_count"] = len(own_attrs)
    if include_attributes:
        item["attributes"] = [_decorate_attr(attr) for attr in own_attrs]
    return item


@lru_cache(maxsize=1)
def _builtin_relation_display_names() -> dict[str, str]:
    """默认本体 YAML 里的关系显示名；用于修复历史定义 name==code 的展示。"""
    from .ontology_compiler import ONTOLOGY_SCHEMA_FALLBACK_PATH

    result: dict[str, str] = {}
    base = Path(ONTOLOGY_SCHEMA_FALLBACK_PATH)
    if not base.is_file():
        base = (
            Path(__file__).resolve().parents[3]
            / "deploy/config/ontology/default.yaml"
        )
    candidates = [base, base.with_name("generic_enterprise.yaml")]
    try:
        from jonex_core.capability.atomic.ontology.registry import OntologyRegistry

        registry = OntologyRegistry()
        for candidate in candidates:
            if not candidate.is_file():
                continue
            schema = registry.load(candidate)
            for rel in schema.relation_types:
                display = getattr(rel, "display_name", None)
                if display and rel.name:
                    result.setdefault(rel.name.lower(), display)
    except Exception:  # noqa: BLE001 — 展示兜底失败不影响接口
        return {}
    return result


def _relation_item(rel: OntologyRelationDef, *, axiom_count: Optional[int] = None,
                   constraint_count: Optional[int] = None) -> dict:
    item = rel.to_dict()
    name = str(item.get("name") or "").strip()
    code = str(item.get("code") or "").strip()
    if code and (not name or name.lower() == code.lower()):
        fallback = _builtin_relation_display_names().get(code.lower())
        if fallback:
            item["name"] = fallback
    if axiom_count is not None:
        item["related_axiom_count"] = axiom_count
    if constraint_count is not None:
        item["related_constraint_count"] = constraint_count
    return item


def _decorate_constraint(
    constraint: OntologyConstraintDef,
    *,
    source: str = "self",
    inherited_from: Optional[str] = None,
    readonly: bool = False,
    targets: Optional[list[str]] = None,
    name: Optional[str] = None,
) -> dict:
    item = constraint.to_dict()
    if targets is not None:
        item["targets"] = list(targets)
    if name is not None:
        item["name"] = name
    if source is not None:
        item["source"] = source
        item["inherited_from"] = inherited_from
        item["readonly"] = readonly
    return item


# ── 删除 / 引用匹配辅助 ─────────────────────────────────────────────────────


def _axiom_matches_object(
    axiom: dict, obj_lower: str, deleted_rel_codes_lower: set[str],
) -> bool:
    for kind, ref_lower, owner_lower in _axiom_refs(axiom):
        if kind == "entity" and ref_lower == obj_lower:
            return True
        if kind == "attribute":
            if owner_lower == obj_lower:
                return True
            if not owner_lower and ref_lower.startswith(obj_lower + "."):
                return True
        if kind == "relation" and ref_lower in deleted_rel_codes_lower:
            return True
    return False


def _axiom_matches_attribute(
    axiom: dict, obj_lower: str, attr_lower: str,
) -> bool:
    full_ref = f"{obj_lower}.{attr_lower}"
    for kind, ref_lower, owner_lower in _axiom_refs(axiom):
        if kind != "attribute":
            continue
        if owner_lower:
            if owner_lower == obj_lower and ref_lower == attr_lower:
                return True
        elif ref_lower in (attr_lower, full_ref):
            return True
    return False


def _axiom_matches_relation(axiom: dict, rel_lower: str) -> bool:
    for kind, ref_lower, _owner in _axiom_refs(axiom):
        if kind == "relation" and ref_lower == rel_lower:
            return True
    return False


def _axiom_matches_object_detail(
    axiom: dict,
    obj_lower: str,
    relation_codes_lower: set[str],
) -> bool:
    for kind, ref_lower, owner_lower in _axiom_refs(axiom):
        if kind == "entity" and ref_lower == obj_lower:
            return True
        if kind == "attribute":
            if owner_lower == obj_lower:
                return True
            if not owner_lower and ref_lower.startswith(obj_lower + "."):
                return True
        if kind == "relation" and ref_lower in relation_codes_lower:
            return True
    return False


# ── 服务实现 ────────────────────────────────────────────────────────────────


class OntologyDefinitionService:
    """本体定义层 CRUD / 详情聚合 / 删除影响面 / compiled 投影。"""

    def __init__(self, *, compiler=None, session_cm=get_db_session):
        self._compiler = compiler or OntologyCompiler()
        self._definition_compiler = OntologyDefinitionCompiler(self._compiler)
        self._session_cm = session_cm

    # ── 前置守卫 / 会话 ─────────────────────────────────────────────

    async def _check_guard(self, tenant_id: str, knowledge_base_id: str) -> None:
        async with self._session_cm() as session:
            await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id,
            )
            if await abstract_schema_managed(session, tenant_id, knowledge_base_id):
                raise _abstract_conflict(knowledge_base_id)

    async def _prepare_read(self, tenant_id: str, knowledge_base_id: str) -> str:
        tenant_id = require_tenant(tenant_id)
        await self._check_guard(tenant_id, knowledge_base_id)
        await ensure_definitions_seeded(
            tenant_id, knowledge_base_id, raise_on_abstract=True,
        )
        return tenant_id

    async def _prepare_write(
        self, tenant_id: str, knowledge_base_id: str, user_id: Optional[str],
    ) -> str:
        tenant_id = require_tenant(tenant_id)
        await self._check_guard(tenant_id, knowledge_base_id)
        await ensure_definitions_seeded(
            tenant_id, knowledge_base_id, user_id=user_id, raise_on_abstract=True,
        )
        return tenant_id

    async def _run_write(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        user_id: Optional[str],
        operation,
    ):
        tenant_id = await self._prepare_write(tenant_id, knowledge_base_id, user_id)
        async with self._session_cm() as session:
            await acquire_definition_lock(session, tenant_id, knowledge_base_id, "write")
            await KnowledgeInfoRepository(session).get_required(
                knowledge_base_id, tenant_id,
            )
            if await abstract_schema_managed(session, tenant_id, knowledge_base_id):
                raise _abstract_conflict(knowledge_base_id)
            result = await operation(session)
            await session.flush()
            await self._definition_compiler.project(
                session, tenant_id, knowledge_base_id,
                edited_by=user_id, lock=False,
            )
            await session.commit()
        await self._compiler.invalidate_cache(tenant_id, knowledge_base_id)
        return result

    async def _load_index(
        self, session, tenant_id: str, knowledge_base_id: str,
    ) -> _DefinitionIndex:
        objects = await OntologyObjectDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        attributes = await OntologyAttributeDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        relations = await OntologyRelationDefRepository(session).list_by_kb(
            tenant_id, knowledge_base_id,
        )
        return _DefinitionIndex(objects, attributes, relations)

    # ── 读取：树 / 对象 / 属性 ──────────────────────────────────────

    async def get_tree(
        self, tenant_id: str, knowledge_base_id: str,
        keyword: Optional[str] = None,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj_by_code = index.by_code
            kw = _clean(keyword).lower() or None

            entities = [
                o for o in index.objects if (o.category or OBJECT_CATEGORY_ENTITY) == OBJECT_CATEGORY_ENTITY
            ]
            # 对象层级来自启用的 subClassOf 公理；停用/其它公理不参与对象树。
            axiom_rows = await OntologyDefinitionAuxRepository(session).list_axioms(
                tenant_id, knowledge_base_id,
            )
            active_subclasses = []
            for row in axiom_rows:
                axiom = _axiom_row_to_dict(row)
                if str(axiom.get("status") or "").strip().lower() != "active":
                    continue
                if str(axiom.get("kind") or "").strip() != "subClassOf":
                    continue
                active_subclasses.append(axiom)
            class_edges = _class_parent_edges(index, active_subclasses)

            # 子节点按启用的 subClassOf 公理映射；同一对象多父会在多个父的
            # children 下重复出现。
            valid_children: dict[str, list[str]] = defaultdict(list)
            resolved_parents: dict[str, list[str]] = {}
            entity_codes = {e.code.lower() for e in entities}
            for entity in entities:
                resolved_parents.setdefault(entity.code.lower(), [])
            for child_code, parent_refs in class_edges.items():
                child_obj = obj_by_code.get(child_code.lower())
                if child_obj is None or child_obj.code.lower() not in entity_codes:
                    continue
                parents: list[str] = []
                for ref in parent_refs or []:
                    parent_code = index.resolve_entity_code(ref)
                    if not parent_code or parent_code.lower() == child_obj.code.lower():
                        continue
                    parent_obj = obj_by_code.get(parent_code.lower())
                    if (
                        not parent_obj
                        or parent_obj.id == child_obj.id
                        or parent_obj.code.lower() not in entity_codes
                    ):
                        continue
                    parents.append(parent_obj.code)
                    valid_children[parent_obj.code.lower()].append(child_obj.code)
                resolved_parents[child_obj.code.lower()] = _dedupe_strings(parents)

            needed: Optional[set[str]] = None
            if kw:
                matched = {
                    e.code.lower() for e in entities
                    if kw in e.code.lower()
                    or kw in (e.name or "").lower()
                    or kw in (e.description or "").lower()
                    or any(
                        kw in str(alias).lower()
                        for alias in ((e.extras or {}).get("aliases") or [])
                    )
                }
                needed = set()
                stack = list(matched)
                visited_ancestors: set[str] = set()
                while stack:
                    cursor = stack.pop()
                    if not cursor or cursor in visited_ancestors:
                        continue
                    visited_ancestors.add(cursor)
                    needed.add(cursor)
                    for parent_code in resolved_parents.get(cursor) or []:
                        parent_lower = parent_code.lower()
                        if parent_lower not in visited_ancestors:
                            stack.append(parent_lower)

            nodes_by_objid = {
                e.id: {
                    "id": e.id,
                    "code": e.code,
                    "name": e.name,
                    "description": e.description or "",
                    "aliases": [
                        str(a).strip()
                        for a in ((e.extras or {}).get("aliases") or [])
                        if str(a).strip()
                    ],
                    "attribute_count": len(index.attrs_of(e)),
                    "is_builtin": bool(e.is_builtin),
                    "children": [],
                }
                for e in entities
            }
            obj_code_to_id = {e.code.lower(): e.id for e in entities}
            order_key = {
                e.code.lower(): (int(e.sort_order or 0), e.code.lower())
                for e in entities
            }
            covered: set[str] = set()

            def build_node(obj, stack: set[str]) -> dict:
                code_lower = obj.code.lower()
                node = nodes_by_objid[obj.id]
                covered.add(code_lower)
                if code_lower in stack:
                    return node
                next_stack = stack | {code_lower}
                children_codes = _dedupe_strings(
                    valid_children.get(code_lower, [])
                )
                child_nodes = []
                for child_code in sorted(
                    children_codes,
                    key=lambda c: order_key.get(c.lower(), (0, c.lower())),
                ):
                    child_lower = child_code.lower()
                    if needed is not None and child_lower not in needed:
                        continue
                    child_obj = obj_by_code.get(child_lower)
                    if child_obj is None:
                        continue
                    child_nodes.append(build_node(child_obj, next_stack))
                node["children"] = child_nodes
                return node

            roots: list[OntologyObjectDef] = []
            for entity in entities:
                code_lower = entity.code.lower()
                if needed is not None and code_lower not in needed:
                    continue
                parents = resolved_parents.get(code_lower) or []
                if needed is not None:
                    has_needed_parent = any(
                        p.lower() in needed and p.lower() != code_lower
                        for p in parents
                    )
                else:
                    has_needed_parent = bool(parents)
                if not has_needed_parent:
                    roots.append(entity)
            roots.sort(key=lambda o: (int(o.sort_order or 0), o.code.lower()))
            root_nodes = [build_node(o, set()) for o in roots]
            # 公理成环时可能没有根节点：剩余对象兜底作为根，避免整棵树消失。
            for entity in sorted(
                entities, key=lambda o: (int(o.sort_order or 0), o.code.lower()),
            ):
                code_lower = entity.code.lower()
                if needed is not None and code_lower not in needed:
                    continue
                if code_lower in covered:
                    continue
                root_nodes.append(build_node(entity, set()))

            groups = [
                {
                    "key": "business",
                    "label": "业务实体",
                    "kind": "business_tree",
                    "nodes": root_nodes,
                },
            ]
            for key, label, category, fallback_code, fallback_name in (
                ("skill", "Skill", OBJECT_CATEGORY_SKILL, "Skill", "Skill"),
                ("action", "Action", OBJECT_CATEGORY_ACTION, "Action", "Action"),
            ):
                builtin = obj_by_code.get(fallback_code.lower())
                if builtin is not None:
                    obj_summary = {
                        "id": builtin.id,
                        "code": builtin.code,
                        "name": builtin.name,
                        "category": builtin.category or category,
                        "is_builtin": bool(builtin.is_builtin),
                        "aliases": [
                            str(a).strip()
                            for a in ((builtin.extras or {}).get("aliases") or [])
                            if str(a).strip()
                        ],
                        "attribute_count": len(index.attrs_of(builtin)),
                    }
                else:
                    obj_summary = {
                        "id": None,
                        "code": fallback_code,
                        "name": fallback_name,
                        "category": category,
                        "is_builtin": True,
                        "aliases": [],
                        "attribute_count": 0,
                    }
                groups.append({
                    "key": key,
                    "label": label,
                    "kind": "builtin_object",
                    "object": obj_summary,
                })
        return {"groups": groups}

    async def list_objects(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        keyword: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
        category: Optional[str] = None,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            objects = await OntologyObjectDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id, keyword=keyword, category=category,
            )
            items = [_object_item(index, obj) for obj in objects]
        return _paginate(items, page, page_size)

    async def get_object_detail(
        self, tenant_id: str, knowledge_base_id: str, object_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})

            constraints = await OntologyConstraintDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            aux = OntologyDefinitionAuxRepository(session)
            axiom_rows = await aux.list_axioms(tenant_id, knowledge_base_id)
            axiom_dicts = [_axiom_row_to_dict(row) for row in axiom_rows]
            active_axioms = [a for a in axiom_dicts if a["status"] == "active"]

            own_attrs = index.attrs_of(obj)
            class_edges = _class_parent_edges(index, active_axioms)
            ancestors = _ancestors_ordered(class_edges, obj.code)
            inherited_attrs, attr_conflicts = _inherited_attributes(
                index, obj, ancestors, own_attrs,
            )
            all_attr_codes = {
                a.code.lower() for a in own_attrs
            } | {a["code"].lower() for a in inherited_attrs}

            # 关联关系（含停用）
            obj_relations = [
                rel for rel in index.relations
                if obj.code.lower() in {c.lower() for c in rel.source_codes or []}
                or obj.code.lower() in {c.lower() for c in rel.target_codes or []}
            ]
            obj_relation_codes_lower = {r.code.lower() for r in obj_relations}
            obj_relation_codes_canonical = {r.code for r in obj_relations}

            # 约束：直接 + 继承
            attr_edges = _attribute_parent_edges(index, active_axioms)
            direct_constraints, inherited_constraints = self._collect_object_constraints(
                index, obj, own_attrs, inherited_attrs, all_attr_codes,
                ancestors, obj_relation_codes_canonical, attr_edges, constraints,
            )

            # 公理：真实 active + 父字段派生；inactive 计入 hidden_axioms_count
            real_axioms = []
            hidden_count = 0
            for axiom in axiom_dicts:
                if not _axiom_matches_object_detail(
                    axiom, obj.code.lower(), obj_relation_codes_lower,
                ):
                    continue
                if axiom["status"] != "active":
                    hidden_count += 1
                    continue
                item = dict(axiom)
                item["expression"] = _render_axiom_expr(
                    item, index.attribute_types(),
                )
                item["derived"] = False
                item["readonly"] = False
                real_axioms.append(item)

            derived_axioms = self._derived_parent_axioms(index, obj, own_attrs)

            attribute_summary = {
                "own": len(own_attrs),
                "inherited": len(inherited_attrs),
                "total": len(own_attrs) + len(inherited_attrs),
            }
            constraint_summary = {
                "own": len(direct_constraints),
                "inherited": len(inherited_constraints),
                "total": len(direct_constraints) + len(inherited_constraints),
            }
            result = {
                "object": {
                    **_object_item(index, obj),
                    "attributes": [_decorate_attr(a) for a in own_attrs],
                },
                "inherited_attributes": inherited_attrs,
                "attribute_summary": attribute_summary,
                "relations": [_relation_item(r) for r in obj_relations],
                "axioms": real_axioms + derived_axioms,
                "constraints": direct_constraints + inherited_constraints,
                "constraint_summary": constraint_summary,
                "hidden_axioms_count": hidden_count,
            }
            if attr_conflicts:
                result["attribute_conflicts"] = attr_conflicts
            return result

    def _collect_object_constraints(
        self,
        index: _DefinitionIndex,
        obj: OntologyObjectDef,
        own_attrs: list,
        inherited_attrs: list[dict],
        all_attr_codes: set[str],
        ancestors: list[str],
        obj_relation_codes: set[str],
        attr_edges: dict,
        constraints: list[OntologyConstraintDef],
    ) -> tuple[list[dict], list[dict]]:
        obj_lower = obj.code.lower()
        rel_lower = {c.lower() for c in obj_relation_codes}
        ancestors_lower = {a.lower() for a in ancestors}

        def is_direct(c: OntologyConstraintDef) -> bool:
            targets = [str(t).strip() for t in (c.targets or [])]
            if c.target_type == CONSTRAINT_TARGET_OBJECT:
                return any(t.lower() == obj_lower for t in targets)
            if c.target_type == CONSTRAINT_TARGET_ATTRIBUTE:
                return any(t.lower().startswith(obj_lower + ".") for t in targets)
            if c.target_type == CONSTRAINT_TARGET_RELATION:
                return any(t.lower() in rel_lower for t in targets)
            return False

        direct: list[dict] = []
        inherited: list[dict] = []
        inherited_keys: set[tuple[str, str]] = set()
        attr_code_map = {a.code.lower(): a.code for a in own_attrs}
        for item in inherited_attrs or []:
            attr_code_map.setdefault(item["code"].lower(), item["code"])

        for constraint in constraints:
            if is_direct(constraint):
                direct.append(_decorate_constraint(constraint))

        for constraint in constraints:
            if (constraint.status or DEFINITION_STATUS_ACTIVE) != DEFINITION_STATUS_ACTIVE:
                continue
            ctype = _copyable_constraint_type(constraint)
            if ctype is None:
                continue
            targets = [str(t).strip() for t in (constraint.targets or []) if str(t).strip()]
            if len(targets) != 1:
                continue
            target = targets[0]
            candidates: list[tuple[str, str]] = []  # (new_target, inherited_from)

            if constraint.target_type == CONSTRAINT_TARGET_OBJECT:
                source_code = index.resolve_entity_code(target) or target
                if source_code.lower() == obj_lower:
                    continue
                if source_code.lower() in ancestors_lower:
                    candidates.append((obj.code, source_code))
            elif constraint.target_type == CONSTRAINT_TARGET_ATTRIBUTE:
                source_attr = index.resolve_attr_ref(target)
                if source_attr is None:
                    continue
                source_owner = index.owner_of(source_attr)
                if source_owner is None:
                    continue
                p_owner = source_owner.code
                p_attr_code = source_attr.code
                # 1) 所属实体是祖先：子类继承同名属性（自身属性或从祖先继承来的属性）。
                if p_owner.lower() != obj_lower and p_owner.lower() in ancestors_lower:
                    d_attr_code = attr_code_map.get(p_attr_code.lower())
                    if d_attr_code:
                        candidates.append(
                            (f"{obj.code}.{d_attr_code}", p_owner),
                        )
                # 2) 属性层次：父属性约束下放到子属性（可跨对象，也可同对象属性间）。
                for child_owner, child_attr in _attr_descendants(
                    attr_edges, (p_owner, p_attr_code),
                ):
                    if child_owner.lower() != obj_lower:
                        continue
                    if (
                        child_owner.lower() == p_owner.lower()
                        and child_attr.lower() == p_attr_code.lower()
                    ):
                        continue
                    candidates.append((f"{obj.code}.{child_attr}", p_owner))

            for new_target, inherited_from in candidates:
                key = (constraint.id, new_target.lower())
                if key in inherited_keys:
                    continue
                inherited_keys.add(key)
                # 已经是直接目标的不重复。
                if any(
                    d.get("source") == "self"
                    and [t.lower() for t in d.get("targets") or []] == [new_target.lower()]
                    and d.get("name") == _strip_descendant_suffix(constraint.name)
                    for d in direct
                ):
                    continue
                item = _decorate_constraint(
                    constraint,
                    source="inherited",
                    inherited_from=inherited_from,
                    readonly=True,
                    targets=[new_target],
                    name=_strip_descendant_suffix(constraint.name),
                )
                item["status"] = DEFINITION_STATUS_ACTIVE
                inherited.append(item)
        return direct, inherited

    def _derived_parent_axioms(
        self, index: _DefinitionIndex, obj: OntologyObjectDef, own_attrs: list,
    ) -> list[dict]:
        items: list[dict] = []
        # 对象类层级由公理表管理；这里只保留属性父属性派生的展示项。
        # 当前对象属性作为子属性的父属性项
        own_attr_refs = {f"{obj.code}.{a.code}".lower(): a for a in own_attrs}
        for attr in own_attrs:
            for ref in attr.parent_attributes or []:
                parent_attr = index.resolve_attr_ref(ref)
                parent_owner = index.owner_of(parent_attr) if parent_attr else None
                if parent_attr and parent_owner:
                    p_owner_code, p_attr_code = parent_owner.code, parent_attr.code
                else:
                    parts = _split_attr_ref(str(ref))
                    if not parts:
                        continue
                    p_owner_code, p_attr_code = parts
                items.append(_derived_axiom(
                    "subPropertyOf",
                    {"kind": "attribute", "ref": attr.code, "owner": obj.code},
                    {"kind": "attribute", "ref": p_attr_code, "owner": p_owner_code},
                    f"DataProperty: {_attribute_manchester(obj.code, attr.code)} "
                    f"SubPropertyOf: {_attribute_manchester(p_owner_code, p_attr_code)}",
                ))
        # 4) 反向：其它属性把当前对象属性设为父属性
        for attr in index.attributes:
            owner = index.owner_of(attr)
            if not owner or attr.id in {a.id for a in own_attrs}:
                continue
            for ref in attr.parent_attributes or []:
                if _clean(ref).lower() in own_attr_refs:
                    parent_attr = own_attr_refs[_clean(ref).lower()]
                    items.append(_derived_axiom(
                        "subPropertyOf",
                        {"kind": "attribute", "ref": attr.code, "owner": owner.code},
                        {"kind": "attribute", "ref": parent_attr.code, "owner": obj.code},
                        f"DataProperty: {_attribute_manchester(owner.code, attr.code)} "
                        f"SubPropertyOf: {_attribute_manchester(obj.code, parent_attr.code)}",
                    ))
        return items

    async def list_attributes(
        self, tenant_id: str, knowledge_base_id: str, object_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            items = [_decorate_attr(a) for a in index.attrs_of(obj)]
        return {"items": items, "total": len(items)}

    # ── 读取：关系 / 约束 ──────────────────────────────────────────

    async def list_relations(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        keyword: Optional[str] = None,
        object_code: Optional[str] = None,
        object_role: Optional[str] = None,
        enabled: Optional[bool] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        enabled_filter = _parse_enabled_filter(enabled)
        role = _clean(object_role).lower() or "all"
        if role not in ("all", "source", "target"):
            raise _invalid(
                "object_role 只允许 all / source / target",
                details={"field": "object_role", "value": role},
            )
        kw = _clean(keyword).lower() or None
        target_lower = _clean(object_code).lower() or None

        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            constraints = await OntologyConstraintDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            axioms = await OntologyDefinitionAuxRepository(session).list_axioms(
                tenant_id, knowledge_base_id,
            )
            axiom_dicts = [_axiom_row_to_dict(row) for row in axioms]

            axiom_count_by_rel: dict[str, int] = defaultdict(int)
            for axiom in axiom_dicts:
                rel_codes = {
                    ref_lower for kind, ref_lower, _owner in _axiom_refs(axiom)
                    if kind == "relation"
                }
                for code in rel_codes:
                    axiom_count_by_rel[code] += 1
            constraint_count_by_rel: dict[str, int] = defaultdict(int)
            for constraint in constraints:
                if constraint.target_type != CONSTRAINT_TARGET_RELATION:
                    continue
                for target in constraint.targets or []:
                    constraint_count_by_rel[_clean(target).lower()] += 1

            items: list[dict] = []
            for rel in index.relations:
                if enabled_filter is not None and bool(rel.enabled) != enabled_filter:
                    continue
                if kw and kw not in (rel.code or "").lower() and kw not in (rel.name or "").lower():
                    continue
                if target_lower:
                    sources = {str(c).lower() for c in (rel.source_codes or [])}
                    targets = {str(c).lower() for c in (rel.target_codes or [])}
                    in_source = target_lower in sources
                    in_target = target_lower in targets
                    if role == "source":
                        if not in_source:
                            continue
                    elif role == "target":
                        if not in_target:
                            continue
                    elif not (in_source or in_target):
                        continue
                items.append(_relation_item(
                    rel,
                    axiom_count=axiom_count_by_rel.get(rel.code.lower(), 0),
                    constraint_count=constraint_count_by_rel.get(rel.code.lower(), 0),
                ))
        return _paginate(items, page, page_size)

    async def get_relation(
        self, tenant_id: str, knowledge_base_id: str, relation_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            rel = index.resolve_relation(relation_code)
            if rel is None:
                raise _not_found("关系", relation_code, {"relation_code": relation_code})
            constraints = await OntologyConstraintDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            axiom_rows = await OntologyDefinitionAuxRepository(session).list_axioms(
                tenant_id, knowledge_base_id,
            )
            rel_lower = rel.code.lower()
            matched_axioms: list[dict] = []
            for row in axiom_rows:
                axiom = _axiom_row_to_dict(row)
                if not _axiom_matches_relation(axiom, rel_lower):
                    continue
                axiom["expression"] = _render_axiom_expr(
                    axiom, index.attribute_types(),
                )
                axiom["derived"] = False
                axiom["readonly"] = False
                matched_axioms.append(axiom)
            matched_constraints = [
                _decorate_constraint(c)
                for c in constraints
                if c.target_type == CONSTRAINT_TARGET_RELATION
                and rel_lower in {str(t).lower() for t in (c.targets or [])}
            ]
            result = _relation_item(
                rel,
                axiom_count=len(matched_axioms),
                constraint_count=len(matched_constraints),
            )
            result["axioms"] = matched_axioms
            result["constraints"] = matched_constraints
            return result

    async def list_constraints(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        keyword: Optional[str] = None,
        target_type: Optional[str] = None,
        target: Optional[str] = None,
        constraint_type: Optional[str] = None,
        status: Optional[str] = None,
        page: Optional[int] = None,
        page_size: Optional[int] = None,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        normalized_target_type: Optional[str] = None
        if target_type:
            normalized_target_type = normalize_constraint_target_type(target_type)
            if normalized_target_type is None:
                raise _invalid(
                    "约束目标类型不合法",
                    details={"field": "target_type", "value": target_type},
                )
        normalized_constraint_type: Optional[str] = None
        if constraint_type:
            normalized_constraint_type = (
                normalize_constraint_type(constraint_type) or _clean(constraint_type).lower()
            )
        status_filter = _normalize_status(status, "status", default="") if status else None
        kw = _clean(keyword).lower() or None
        target_lower = _clean(target).lower() or None

        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            constraints = await OntologyConstraintDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            display_parts: dict[str, str] = {}
            for constraint in constraints:
                parts = [constraint.name or ""]
                parts.extend(str(t) for t in constraint.targets or [])
                for raw_target in constraint.targets or []:
                    value = _clean(raw_target)
                    obj = index.resolve_entity(value)
                    if obj is not None:
                        parts.extend([obj.name or "", obj.code or ""])
                        continue
                    attr = index.resolve_attr_ref(value)
                    if attr is not None:
                        owner = index.owner_of(attr)
                        parts.extend([attr.name or "", attr.code or ""])
                        if owner:
                            parts.extend([owner.name or "", owner.code or ""])
                    else:
                        rel = index.resolve_relation(value)
                        if rel is not None:
                            parts.extend([rel.name or "", rel.code or ""])
                display_parts[constraint.id] = " ".join(p for p in parts if p).lower()

            items: list[dict] = []
            for constraint in constraints:
                if normalized_target_type and constraint.target_type != normalized_target_type:
                    continue
                if normalized_constraint_type and (
                    constraint.constraint_type or ""
                ).lower() != normalized_constraint_type:
                    continue
                if status_filter and (constraint.status or "") != status_filter:
                    continue
                if target_lower and target_lower not in {
                    str(t).lower() for t in (constraint.targets or [])
                }:
                    continue
                if kw and kw not in display_parts.get(constraint.id, ""):
                    continue
                items.append(constraint.to_dict())
        return _paginate(items, page, page_size)

    async def get_constraint(
        self, tenant_id: str, knowledge_base_id: str, constraint_id: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            row = await OntologyConstraintDefRepository(session).get_by_id_tenant(
                tenant_id, knowledge_base_id, constraint_id,
            )
            if row is None:
                raise _not_found("约束", constraint_id, {"constraint_id": constraint_id})
            return row.to_dict()

    # ── 对象写操作 ──────────────────────────────────────────────────

    async def create_object(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})
        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            code = _require_code(data.get("code"), "code")
            category = _clean(data.get("category")).lower() or OBJECT_CATEGORY_ENTITY
            if category != OBJECT_CATEGORY_ENTITY or data.get("is_builtin") is True:
                raise _invalid(
                    "仅支持创建业务实体对象（内置 Skill / Action 由系统维护）",
                    details={"field": "category", "value": category},
                )
            if any(o.code.lower() == code.lower() for o in index.objects):
                raise _invalid(
                    f"对象编码已存在: {code}",
                    details={"field": "code", "value": code, "reason": "duplicate"},
                    key="err.ontology.entity_code_duplicate",
                    params={"name": code},
                )
            name = _require_text(data.get("name"), "name")
            if any(o.name == name for o in index.objects):
                raise _invalid(
                    f"对象名称重复: {name}",
                    details={"field": "name", "value": name, "reason": "duplicate"},
                    key="err.ontology.entity_name_duplicate",
                    params={"name": name},
                )
            description = _optional_text(data.get("description"), "description")
            requirement = _optional_text(data.get("requirement"), "requirement")
            aliases = _object_alias_list(data.get("aliases")) if "aliases" in data else []
            sort_order = _int_value(data.get("sort_order", 0), "sort_order")
            attrs_payload = data.get("attributes")
            if attrs_payload is not None and not isinstance(attrs_payload, list):
                raise _invalid(
                    "attributes 必须是数组",
                    details={"field": "attributes", "reason": "invalid_list"},
                )
            attr_specs: list[dict] = []
            seen_codes: set[str] = set()
            for idx, item in enumerate(attrs_payload or []):
                if not isinstance(item, dict):
                    raise _invalid(
                        "属性项必须是对象",
                        details={"field": "attributes", "index": idx},
                    )
                spec = _validate_attribute_payload(
                    item, existing=None, default_sort_order=idx,
                )
                if spec["code"].lower() in seen_codes:
                    raise _invalid(
                        f"属性编码重复: {spec['code']}",
                        details={"field": "attributes", "reason": "duplicate", "code": spec["code"]},
                        key="err.ontology.attr_code_duplicate",
                        params={"name": name, "attr_name": spec["code"]},
                    )
                seen_codes.add(spec["code"].lower())
                attr_specs.append(spec)

            obj = OntologyObjectDef(
                id=f"o_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                code=code,
                name=name,
                description=description,
                category=OBJECT_CATEGORY_ENTITY,
                requirement=requirement,
                is_builtin=False,
                sort_order=sort_order,
                extras={
                    "status": "active",
                    **({"aliases": aliases} if aliases else {}),
                },
                created_by=user_id,
                updated_by=user_id,
            )
            await OntologyObjectDefRepository(session).create(obj)
            attr_repo = OntologyAttributeDefRepository(session)
            for spec in attr_specs:
                await attr_repo.create(OntologyAttributeDef(
                    id=f"a_{uuid.uuid4().hex}",
                    tenant_id=tenant_id,
                    knowledge_base_id=knowledge_base_id,
                    object_id=obj.id,
                    code=spec["code"],
                    name=spec["name"],
                    description=spec["description"],
                    data_type=spec["data_type"],
                    required=spec["required"],
                    is_builtin=False,
                    parent_attributes=spec["parent_attributes"],
                    enum_values=spec["enum_values"],
                    sort_order=spec["sort_order"],
                    extras=spec["extras"],
                    created_by=user_id,
                    updated_by=user_id,
                ))
            await session.flush()
            await _validate_attr_parents(session, tenant_id, knowledge_base_id, user_id)
            await _check_inherited_attr_conflicts(
                session, tenant_id, knowledge_base_id, obj.code,
            )
            fresh = await self._load_index(session, tenant_id, knowledge_base_id)
            fresh_obj = fresh.resolve_entity(obj.code)
            return _object_item(fresh, fresh_obj)

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def update_object(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})
        tenant_id = require_tenant(tenant_id)

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            if obj.is_builtin:
                raise _unsupported(
                    BUILTIN_OBJECT_IMMUTABLE_MSG,
                    details={
                        "field": "object",
                        "code": obj.code,
                        "reason": "builtin_object_immutable",
                    },
                )
            obj.updated_by = user_id
            if "code" in data and data.get("code") is not None:
                if _clean(data.get("code")) != obj.code:
                    raise _conflict(
                        "对象编码创建后不可修改",
                        details={"field": "code", "reason": "immutable"},
                    )
            if "name" in data:
                new_name = _require_text(data.get("name"), "name")
                if any(o.name == new_name and o.id != obj.id for o in index.objects):
                    raise _invalid(
                        f"对象名称重复: {new_name}",
                        details={"field": "name", "value": new_name, "reason": "duplicate"},
                        key="err.ontology.entity_name_duplicate",
                        params={"name": new_name},
                    )
                obj.name = new_name
            if "description" in data:
                obj.description = _optional_text(data.get("description"), "description")
            if "requirement" in data:
                obj.requirement = _optional_text(data.get("requirement"), "requirement")
            if "aliases" in data:
                aliases = _object_alias_list(data.get("aliases"))
                extras = dict(obj.extras or {})
                if aliases:
                    extras["aliases"] = aliases
                else:
                    extras.pop("aliases", None)
                obj.extras = extras
                obj.updated_by = user_id
            if "sort_order" in data:
                obj.sort_order = _int_value(data.get("sort_order"), "sort_order")
            # 对象定义不接收父类字段；类层级由公理维护。

            if "attributes" in data:
                raw_attrs = data.get("attributes")
                if not isinstance(raw_attrs, list):
                    raise _invalid(
                        "attributes 必须是数组",
                        details={"field": "attributes", "reason": "invalid_list"},
                    )
                existing_attrs = index.attrs_of(obj)
                by_id = {a.id: a for a in existing_attrs}
                by_code = {a.code.lower(): a for a in existing_attrs}
                matched_ids: set[str] = set()
                payload_codes: set[str] = set()
                attr_repo = OntologyAttributeDefRepository(session)
                for idx, item in enumerate(raw_attrs):
                    if not isinstance(item, dict):
                        raise _invalid(
                            "属性项必须是对象",
                            details={"field": "attributes", "index": idx},
                        )
                    item_id = _clean(item.get("id"))
                    item_code = _clean(item.get("code"))
                    if item_code:
                        if item_code.lower() in payload_codes:
                            raise _invalid(
                                f"属性编码重复: {item_code}",
                                details={"field": "attributes", "reason": "duplicate", "code": item_code},
                                key="err.ontology.attr_code_duplicate",
                                params={"name": obj.code, "attr_name": item_code},
                            )
                        payload_codes.add(item_code.lower())
                    existing_attr = None
                    if item_id:
                        existing_attr = by_id.get(item_id)
                        if existing_attr is None:
                            raise _invalid(
                                "属性不存在",
                                details={"field": "attributes", "id": item_id},
                            )
                        if item_code and item_code != existing_attr.code:
                            raise _conflict(
                                "属性编码创建后不可修改",
                                details={
                                    "field": "code",
                                    "attribute_code": existing_attr.code,
                                    "reason": "immutable",
                                },
                            )
                    elif item_code:
                        existing_attr = by_code.get(item_code.lower())
                    if existing_attr is not None:
                        if existing_attr.is_builtin:
                            raise _unsupported(
                                BUILTIN_ATTRIBUTE_IMMUTABLE_MSG,
                                details={
                                    "field": "attribute",
                                    "attribute_code": existing_attr.code,
                                    "reason": "builtin_attribute_immutable",
                                },
                            )
                        if existing_attr.id in matched_ids:
                            raise _invalid(
                                f"属性编码重复: {existing_attr.code}",
                                details={"field": "attributes", "reason": "duplicate"},
                                key="err.ontology.attr_code_duplicate",
                                params={"name": obj.code, "attr_name": existing_attr.code},
                            )
                        spec = _validate_attribute_payload(
                            item, existing=existing_attr, default_sort_order=idx,
                        )
                        for key in (
                            "name", "description", "data_type", "required",
                            "parent_attributes", "enum_values", "sort_order",
                            "extras",
                        ):
                            setattr(existing_attr, key, spec[key])
                        existing_attr.updated_by = user_id
                        matched_ids.add(existing_attr.id)
                    else:
                        spec = _validate_attribute_payload(
                            item, existing=None, default_sort_order=idx,
                        )
                        code_lower = spec["code"].lower()
                        if any(a.code.lower() == code_lower for a in existing_attrs):
                            raise _invalid(
                                f"属性编码重复: {spec['code']}",
                                details={
                                    "field": "attributes", "reason": "duplicate",
                                    "code": spec["code"],
                                },
                                key="err.ontology.attr_code_duplicate",
                                params={"name": obj.code, "attr_name": spec["code"]},
                            )
                        await attr_repo.create(OntologyAttributeDef(
                            id=f"a_{uuid.uuid4().hex}",
                            tenant_id=tenant_id,
                            knowledge_base_id=knowledge_base_id,
                            object_id=obj.id,
                            code=spec["code"],
                            name=spec["name"],
                            description=spec["description"],
                            data_type=spec["data_type"],
                            required=spec["required"],
                            is_builtin=False,
                            parent_attributes=spec["parent_attributes"],
                            enum_values=spec["enum_values"],
                            sort_order=spec["sort_order"],
                            extras=spec["extras"],
                            created_by=user_id,
                            updated_by=user_id,
                        ))
                await session.flush()
                # 未出现在数组中的现有属性：内置保护；普通属性软删并级联。
                removed_attrs = [
                    a for a in existing_attrs if a.id not in matched_ids
                ]
                for old_attr in removed_attrs:
                    if old_attr.is_builtin:
                        raise _unsupported(
                            BUILTIN_ATTRIBUTE_IMMUTABLE_MSG,
                            details={
                                "field": "attribute",
                                "attribute_code": old_attr.code,
                                "reason": "builtin_attribute_immutable",
                            },
                        )
                    await _cascade_delete_attribute(
                        session, tenant_id, knowledge_base_id,
                        obj.code, old_attr.code, user_id=user_id,
                    )
                    await session.flush()
            else:
                await session.flush()

            await _validate_attr_parents(session, tenant_id, knowledge_base_id, user_id)
            await _check_inherited_attr_conflicts(
                session, tenant_id, knowledge_base_id, obj.code,
            )
            fresh = await self._load_index(session, tenant_id, knowledge_base_id)
            fresh_obj = fresh.resolve_entity(obj.code)
            return _object_item(fresh, fresh_obj)

        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def delete_object(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        user_id: Optional[str] = None,
    ) -> dict:
        tenant_id = require_tenant(tenant_id)

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            if obj.is_builtin:
                raise _unsupported(
                    BUILTIN_OBJECT_IMMUTABLE_MSG,
                    details={
                        "field": "object",
                        "code": obj.code,
                        "reason": "builtin_object_immutable",
                    },
                )
            impact, plan = await _build_object_delete_plan(
                session, tenant_id, knowledge_base_id, index, obj, self,
            )
            await _apply_delete_plan(session, plan, user_id)
            await session.flush()
            return {
                "deleted": True,
                "target": impact["target"],
                "summary": impact["summary"],
            }

        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def get_object_delete_impact(
        self, tenant_id: str, knowledge_base_id: str, object_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            if obj.is_builtin:
                raise _unsupported(
                    BUILTIN_OBJECT_IMMUTABLE_MSG,
                    details={
                        "field": "object",
                        "code": obj.code,
                        "reason": "builtin_object_immutable",
                    },
                )
            impact, _plan = await _build_object_delete_plan(
                session, tenant_id, knowledge_base_id, index, obj, self,
            )
            return impact

    # ── 属性写操作 ──────────────────────────────────────────────────

    async def create_attribute(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            existing_attrs = index.attrs_of(obj)
            code = _require_code(data.get("code"), "code")
            if any(a.code.lower() == code.lower() for a in existing_attrs):
                raise _invalid(
                    f"属性编码重复: {code}",
                    details={"field": "code", "value": code, "reason": "duplicate"},
                    key="err.ontology.attr_code_duplicate",
                    params={"name": obj.code, "attr_name": code},
                )
            spec = _validate_attribute_payload(
                data, existing=None, default_sort_order=len(existing_attrs),
            )
            attr = OntologyAttributeDef(
                id=f"a_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                object_id=obj.id,
                code=spec["code"],
                name=spec["name"],
                description=spec["description"],
                data_type=spec["data_type"],
                required=spec["required"],
                is_builtin=False,
                parent_attributes=spec["parent_attributes"],
                enum_values=spec["enum_values"],
                sort_order=spec["sort_order"],
                extras=spec["extras"],
                created_by=user_id,
                updated_by=user_id,
            )
            await OntologyAttributeDefRepository(session).create(attr)
            await session.flush()
            await _validate_attr_parents(session, tenant_id, knowledge_base_id, user_id)
            await _check_inherited_attr_conflicts(
                session, tenant_id, knowledge_base_id, obj.code,
            )
            return attr.to_dict()

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def update_attribute(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        attribute_code: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj = index.resolve_entity(object_code)
            if obj is None:
                raise _not_found("对象", object_code, {"object_code": object_code})
            attr = next(
                (
                    a for a in index.attrs_of(obj)
                    if a.code.lower() == _clean(attribute_code).lower()
                ),
                None,
            )
            if attr is None:
                raise _not_found(
                    "属性", attribute_code,
                    {"object_code": object_code, "attribute_code": attribute_code},
                )
            if attr.is_builtin:
                raise _unsupported(
                    BUILTIN_ATTRIBUTE_IMMUTABLE_MSG,
                    details={
                        "field": "attribute",
                        "attribute_code": attr.code,
                        "reason": "builtin_attribute_immutable",
                    },
                )
            if "code" in data and data.get("code") is not None:
                if _clean(data.get("code")) != attr.code:
                    raise _conflict(
                        "属性编码创建后不可修改",
                        details={
                            "field": "code",
                            "attribute_code": attr.code,
                            "reason": "immutable",
                        },
                    )
            spec = _validate_attribute_payload(data, existing=attr)
            for key in (
                "name", "description", "data_type", "required",
                "parent_attributes", "enum_values", "sort_order", "extras",
            ):
                setattr(attr, key, spec[key])
            attr.updated_by = user_id
            await session.flush()
            await _validate_attr_parents(session, tenant_id, knowledge_base_id, user_id)
            await _check_inherited_attr_conflicts(
                session, tenant_id, knowledge_base_id, obj.code,
            )
            return attr.to_dict()

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def delete_attribute(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        attribute_code: str,
        user_id: Optional[str] = None,
    ) -> dict:
        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj, attr = _resolve_object_attr(index, object_code, attribute_code)
            if attr.is_builtin:
                raise _unsupported(
                    BUILTIN_ATTRIBUTE_IMMUTABLE_MSG,
                    details={
                        "field": "attribute",
                        "attribute_code": attr.code,
                        "reason": "builtin_attribute_immutable",
                    },
                )
            impact, plan = await _build_attribute_delete_plan(
                session, tenant_id, knowledge_base_id, index, obj, attr,
            )
            await _apply_delete_plan(session, plan, user_id)
            await session.flush()
            return {
                "deleted": True,
                "target": impact["target"],
                "summary": impact["summary"],
            }

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def get_attribute_delete_impact(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        object_code: str,
        attribute_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            obj, attr = _resolve_object_attr(index, object_code, attribute_code)
            if attr.is_builtin:
                raise _unsupported(
                    BUILTIN_ATTRIBUTE_IMMUTABLE_MSG,
                    details={
                        "field": "attribute",
                        "attribute_code": attr.code,
                        "reason": "builtin_attribute_immutable",
                    },
                )
            impact, _plan = await _build_attribute_delete_plan(
                session, tenant_id, knowledge_base_id, index, obj, attr,
            )
            return impact

    # ── 关系写操作 ──────────────────────────────────────────────────

    async def create_relation(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            code = _require_code(data.get("code"), "code")
            if any(r.code.lower() == code.lower() for r in index.relations):
                raise _invalid(
                    f"关系编码重复: {code}",
                    details={"field": "code", "value": code, "reason": "duplicate"},
                    key="err.ontology.relation_code_duplicate",
                    params={"name": code},
                )
            spec = _validate_relation_payload(
                index, data, existing=None,
                default_sort_order=len(index.relations),
                self_code=code,
            )
            rel = OntologyRelationDef(
                id=f"r_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                code=spec["code"],
                name=spec["name"],
                description=spec["description"],
                source_codes=spec["source_codes"],
                target_codes=spec["target_codes"],
                cardinality=spec["cardinality"],
                inverse_code=spec["inverse_code"],
                enabled=spec["enabled"],
                sort_order=spec["sort_order"],
                extras=spec["extras"],
                created_by=user_id,
                updated_by=user_id,
            )
            await OntologyRelationDefRepository(session).create(rel)
            await session.flush()
            return _relation_item(rel, axiom_count=0, constraint_count=0)

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def update_relation(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        relation_code: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            rel = index.resolve_relation(relation_code)
            if rel is None:
                raise _not_found(
                    "关系", relation_code, {"relation_code": relation_code},
                )
            if "code" in data and data.get("code") is not None:
                if _clean(data.get("code")) != rel.code:
                    raise _conflict(
                        "关系编码创建后不可修改",
                        details={"field": "code", "reason": "immutable"},
                    )
            was_enabled = bool(rel.enabled)
            old_inverse = _clean(rel.inverse_code) or _clean(
                (rel.extras or {}).get("legacy_inverse_of")
            )
            spec = _validate_relation_payload(
                index, data, existing=rel, self_code=rel.code,
            )
            new_inverse = spec["inverse_code"] or _clean(
                (spec["extras"] or {}).get("legacy_inverse_of")
            )
            rel.name = spec["name"]
            rel.description = spec["description"]
            rel.source_codes = spec["source_codes"]
            rel.target_codes = spec["target_codes"]
            rel.cardinality = spec["cardinality"]
            rel.inverse_code = spec["inverse_code"]
            rel.enabled = spec["enabled"]
            rel.sort_order = spec["sort_order"]
            rel.extras = spec["extras"]
            rel.updated_by = user_id
            # 互逆关系改向/解除时，旧对方仍指向本关系会造成投影冲突，一并清理。
            if old_inverse and old_inverse.lower() != new_inverse.lower():
                old_target = index.resolve_relation(old_inverse)
                if old_target is not None and old_target.id != rel.id:
                    if _clear_relation_back_reference(old_target, rel.code):
                        old_target.updated_by = user_id
            await session.flush()
            axiom_counts, constraint_counts = await _relation_counts(
                session, tenant_id, knowledge_base_id, rel.code,
            )
            result = _relation_item(
                rel,
                axiom_count=axiom_counts.get(rel.code.lower(), 0),
                constraint_count=constraint_counts.get(rel.code.lower(), 0),
            )
            if was_enabled and not rel.enabled:
                warnings = await _relation_disable_warnings(
                    session, tenant_id, knowledge_base_id, rel.code,
                )
                if warnings:
                    result["warnings"] = warnings
            return result

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def set_relation_enabled(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        relation_code: str,
        enabled,
        user_id: Optional[str] = None,
    ) -> dict:
        if isinstance(enabled, dict):
            enabled = enabled.get("enabled")
        enabled_value = _bool_value(enabled, "enabled")

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            rel = index.resolve_relation(relation_code)
            if rel is None:
                raise _not_found(
                    "关系", relation_code, {"relation_code": relation_code},
                )
            if bool(rel.enabled) == enabled_value:
                axiom_counts, constraint_counts = await _relation_counts(
                    session, tenant_id, knowledge_base_id, rel.code,
                )
                return _relation_item(
                    rel,
                    axiom_count=axiom_counts.get(rel.code.lower(), 0),
                    constraint_count=constraint_counts.get(rel.code.lower(), 0),
                )
            if not enabled_value:
                referencing = sorted({
                    other.code for other in index.relations
                    if other.id != rel.id
                    and (
                        _clean(other.inverse_code).lower() == rel.code.lower()
                        or _clean((other.extras or {}).get("legacy_inverse_of")).lower()
                        == rel.code.lower()
                    )
                })
                if referencing:
                    raise _conflict(
                        f"关系 {rel.code} 正被其它关系的逆关系引用，无法停用",
                        details={
                            "field": "inverse_code",
                            "referencing_relation_codes": referencing,
                        },
                        key="err.ontology.relation_inverse_referenced",
                        params={"relation_code": rel.code},
                    )
            else:
                # 启用时重新校验端点存在与逆关系合法。
                _validate_relation_endpoints(index, rel.source_codes, "source_codes")
                _validate_relation_endpoints(index, rel.target_codes, "target_codes")
                if rel.inverse_code:
                    _validate_relation_inverse(
                        index, rel.code, rel.inverse_code,
                        self_id=rel.id,
                    )
            rel.enabled = enabled_value
            rel.updated_by = user_id
            await session.flush()
            axiom_counts, constraint_counts = await _relation_counts(
                session, tenant_id, knowledge_base_id, rel.code,
            )
            result = _relation_item(
                rel,
                axiom_count=axiom_counts.get(rel.code.lower(), 0),
                constraint_count=constraint_counts.get(rel.code.lower(), 0),
            )
            if not enabled_value:
                warnings = await _relation_disable_warnings(
                    session, tenant_id, knowledge_base_id, rel.code,
                )
                if warnings:
                    result["warnings"] = warnings
            return result

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def delete_relation(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        relation_code: str,
        user_id: Optional[str] = None,
    ) -> dict:
        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            rel = index.resolve_relation(relation_code)
            if rel is None:
                raise _not_found(
                    "关系", relation_code, {"relation_code": relation_code},
                )
            impact, plan = await _build_relation_delete_plan(
                session, tenant_id, knowledge_base_id, index, rel,
            )
            await _apply_delete_plan(session, plan, user_id)
            await session.flush()
            return {
                "deleted": True,
                "target": impact["target"],
                "summary": impact["summary"],
            }

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def get_relation_delete_impact(
        self, tenant_id: str, knowledge_base_id: str, relation_code: str,
    ) -> dict:
        tenant_id = await self._prepare_read(tenant_id, knowledge_base_id)
        async with self._session_cm() as session:
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            rel = index.resolve_relation(relation_code)
            if rel is None:
                raise _not_found(
                    "关系", relation_code, {"relation_code": relation_code},
                )
            impact, _plan = await _build_relation_delete_plan(
                session, tenant_id, knowledge_base_id, index, rel,
            )
            return impact

    # ── 约束写操作 ──────────────────────────────────────────────────

    async def create_constraint(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            constraints = await OntologyConstraintDefRepository(session).list_by_kb(
                tenant_id, knowledge_base_id,
            )
            spec = _validate_constraint_payload_data(
                index, constraints, data, existing=None,
            )
            row = OntologyConstraintDef(
                id=f"c_{uuid.uuid4().hex}",
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base_id,
                name=spec["name"],
                target_type=spec["target_type"],
                targets=spec["targets"],
                constraint_type=spec["constraint_type"],
                status=spec["status"],
                expression=spec["expression"],
                suggestion=spec["suggestion"],
                extras=spec["extras"],
                created_by=user_id,
                updated_by=user_id,
            )
            await OntologyConstraintDefRepository(session).create(row)
            await session.flush()
            return row.to_dict()

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def update_constraint(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        constraint_id: str,
        data: dict,
        user_id: Optional[str] = None,
    ) -> dict:
        if not isinstance(data, dict):
            raise _invalid("请求体必须是对象", details={"field": "body"})

        async def op(session):
            repo = OntologyConstraintDefRepository(session)
            row = await repo.get_by_id_tenant(
                tenant_id, knowledge_base_id, constraint_id,
            )
            if row is None:
                raise _not_found(
                    "约束", constraint_id, {"constraint_id": constraint_id},
                )
            index = await self._load_index(session, tenant_id, knowledge_base_id)
            constraints = await repo.list_by_kb(tenant_id, knowledge_base_id)
            spec = _validate_constraint_payload_data(
                index, constraints, data, existing=row,
            )
            row.name = spec["name"]
            row.target_type = spec["target_type"]
            row.targets = spec["targets"]
            row.constraint_type = spec["constraint_type"]
            row.status = spec["status"]
            row.expression = spec["expression"]
            row.suggestion = spec["suggestion"]
            row.extras = spec["extras"]
            row.updated_by = user_id
            await session.flush()
            return row.to_dict()

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)

    async def delete_constraint(
        self,
        tenant_id: str,
        knowledge_base_id: str,
        constraint_id: str,
        user_id: Optional[str] = None,
    ) -> dict:
        async def op(session):
            repo = OntologyConstraintDefRepository(session)
            row = await repo.get_by_id_tenant(
                tenant_id, knowledge_base_id, constraint_id,
            )
            if row is None:
                raise _not_found(
                    "约束", constraint_id, {"constraint_id": constraint_id},
                )
            row.is_deleted = 1
            row.updated_by = user_id
            await session.flush()
            return {"deleted": True}

        tenant_id = require_tenant(tenant_id)
        return await self._run_write(tenant_id, knowledge_base_id, user_id, op)


# ════════════════════════════════════════════════════════════════════════════
# 模块级校验 / 级联辅助
# ════════════════════════════════════════════════════════════════════════════


def _validate_attribute_payload(
    data: dict,
    *,
    existing: Optional[OntologyAttributeDef] = None,
    default_sort_order: int = 0,
) -> dict:
    """校验属性创建 / 更新入参并返回归一化字段（不落库、不校验父属性引用）。"""
    if "code" in data and data.get("code") is not None:
        payload_code = _clean(data.get("code"))
        if existing is not None:
            if payload_code and payload_code != existing.code:
                raise _conflict(
                    "属性编码创建后不可修改",
                    details={
                        "field": "code",
                        "attribute_code": existing.code,
                        "reason": "immutable",
                    },
                )
    if existing is not None:
        code = existing.code
    else:
        code = _require_code(data.get("code"), "code")

    if "name" in data:
        name = _require_text(data.get("name"), "name")
    elif existing is not None:
        name = existing.name
    else:
        name = _require_text(data.get("name"), "name")

    if "description" in data:
        description = _optional_text(data.get("description"), "description")
    elif existing is not None:
        description = existing.description or ""
    else:
        description = ""

    if "data_type" in data:
        raw_type = data.get("data_type")
        if not isinstance(raw_type, str) or not raw_type.strip():
            raise _invalid(
                "data_type 不能为空",
                details={"field": "data_type", "reason": "required"},
            )
        data_type = raw_type.strip().lower()
    elif existing is not None:
        data_type = existing.data_type or "string"
    else:
        raise _invalid(
            "data_type 不能为空",
            details={"field": "data_type", "reason": "required"},
        )
    if data_type not in ATTRIBUTE_DATA_TYPES:
        raise _invalid(
            f"属性数据类型不合法: {data_type}",
            details={"field": "data_type", "value": data_type, "reason": "invalid_type"},
            key="err.ontology.invalid_attribute_type",
            params={"attr_type": data_type},
        )

    if "required" in data:
        required = _bool_value(data.get("required"), "required")
    elif existing is not None:
        required = bool(existing.required)
    else:
        required = False

    if "parent_attributes" in data:
        parent_attributes = _string_list(
            data.get("parent_attributes"), "parent_attributes",
        )
    elif existing is not None:
        parent_attributes = list(existing.parent_attributes or [])
    else:
        parent_attributes = []

    if data_type != ATTRIBUTE_TYPE_ENUM:
        if "enum_values" in data:
            raw_enum = data.get("enum_values")
            if raw_enum not in (None, []):
                parsed = _string_list(raw_enum, "enum_values")
                if parsed:
                    raise _invalid(
                        "仅 enum 类型属性可使用 enum_values",
                        details={
                            "field": "enum_values",
                            "reason": "enum_type_required",
                        },
                    )
        enum_values = []
    else:
        if "enum_values" in data:
            enum_values = _string_list(data.get("enum_values"), "enum_values")
        elif existing is not None:
            enum_values = list(existing.enum_values or [])
        else:
            enum_values = []

    if "sort_order" in data:
        sort_order = _int_value(data.get("sort_order"), "sort_order")
    elif existing is not None:
        sort_order = int(existing.sort_order or 0)
    else:
        sort_order = int(default_sort_order)

    extras = dict(existing.extras or {}) if existing is not None else {
        "is_primary_key": False,
    }
    if "is_primary_key" in data:
        extras["is_primary_key"] = _bool_value(data.get("is_primary_key"), "is_primary_key")
    return {
        "code": code,
        "name": name,
        "description": description,
        "data_type": data_type,
        "required": required,
        "parent_attributes": parent_attributes,
        "enum_values": enum_values,
        "sort_order": sort_order,
        "extras": extras,
    }


async def _validate_attr_parents(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    user_id: Optional[str] = None,
) -> None:
    """全量校验属性父属性：存在、非自身、类型兼容、无环；顺带规范化引用。"""
    index = await _load_index_for_session(session, tenant_id, knowledge_base_id)
    edges: dict[tuple[str, str], set[tuple[str, str]]] = defaultdict(set)
    changed = False
    for attr in index.attributes:
        owner = index.owner_of(attr)
        if owner is None:
            continue
        self_ref = f"{owner.code}.{attr.code}".lower()
        canonical_refs: list[str] = []
        for raw in attr.parent_attributes or []:
            parts = _split_attr_ref(str(raw))
            if parts is None:
                raise _invalid(
                    f"父属性引用格式不合法: {raw}",
                    details={
                        "field": "parent_attributes",
                        "attribute_code": attr.code,
                        "ref": str(raw),
                        "reason": "invalid_ref",
                    },
                    key="err.ontology.parent_attributes_invalid",
                )
            owner_code = index.resolve_entity_code(parts[0])
            if not owner_code:
                raise _invalid(
                    f"父属性引用的对象不存在: {raw}",
                    details={
                        "field": "parent_attributes",
                        "attribute_code": attr.code,
                        "ref": str(raw),
                        "reason": "not_found",
                    },
                    key="err.ontology.parent_attributes_missing",
                )
            parent_attr = index.attr_by_ref.get(
                f"{owner_code}.{parts[1]}".lower(),
            )
            parent_owner = index.owner_of(parent_attr) if parent_attr else None
            if parent_attr is None or parent_owner is None:
                raise _invalid(
                    f"父属性不存在: {raw}",
                    details={
                        "field": "parent_attributes",
                        "attribute_code": attr.code,
                        "ref": str(raw),
                        "reason": "not_found",
                    },
                    key="err.ontology.parent_attributes_missing",
                )
            canonical = f"{parent_owner.code}.{parent_attr.code}"
            if canonical.lower() == self_ref:
                raise _invalid(
                    "属性不能把自己设为父属性",
                    details={
                        "field": "parent_attributes",
                        "attribute_code": attr.code,
                        "ref": canonical,
                        "reason": "self",
                    },
                    key="err.ontology.parent_attributes_self",
                )
            if not _type_compatible(attr.data_type, parent_attr.data_type):
                raise _invalid(
                    f"父属性类型不兼容: {self_ref} -> {canonical}",
                    details={
                        "field": "parent_attributes",
                        "attribute_code": attr.code,
                        "ref": canonical,
                        "reason": "type_incompatible",
                        "attribute_type": attr.data_type,
                        "parent_type": parent_attr.data_type,
                    },
                    key="err.ontology.parent_attributes_type",
                )
            canonical_refs.append(canonical)
            edges[(owner.code, attr.code)].add(
                (parent_owner.code, parent_attr.code),
            )
        canonical_refs = _dedupe_strings(canonical_refs)
        if canonical_refs != list(attr.parent_attributes or []):
            attr.parent_attributes = canonical_refs
            attr.updated_by = user_id
            changed = True
    cycle = _find_cycle(edges)
    if cycle:
        rendered = [
            f"{node[0]}.{node[1]}" if isinstance(node, tuple) else str(node)
            for node in cycle
        ]
        raise _invalid(
            "属性父属性设置形成环: " + " -> ".join(rendered),
            details={"field": "parent_attributes", "cycle": rendered},
            key="err.ontology.parent_attributes_cycle",
        )
    if changed:
        await session.flush()


async def _check_inherited_attr_conflicts(
    session, tenant_id: str, knowledge_base_id: str,
    object_code: Optional[str],
) -> None:
    """多父同名属性类型不兼容时阻断保存。

    传 `object_code` 时检查该对象及其后代；`None` 表示检查全部对象。
    """
    index = await _load_index_for_session(session, tenant_id, knowledge_base_id)
    if object_code is None:
        target_codes = [o.code for o in index.objects]
    else:
        target_codes = [object_code]
    aux = OntologyDefinitionAuxRepository(session)
    axiom_rows = await aux.list_axioms(tenant_id, knowledge_base_id)
    active_axioms = [
        _axiom_row_to_dict(row) for row in axiom_rows
        if str(row.status or "").strip().lower() == "active"
    ]
    edges = _class_parent_edges(index, active_axioms)
    if object_code is not None:
        root_code = _clean(object_code).lower()
        target_codes = [
            obj.code for obj in index.objects
            if obj.code.lower() == root_code
            or any(
                str(ancestor).lower() == root_code
                for ancestor in _ancestors_ordered(edges, obj.code)
            )
        ]
        if not target_codes:
            target_codes = [object_code]
    for target_code in target_codes:
        obj = index.by_code.get(_clean(target_code).lower())
        if obj is None:
            continue
        ancestors = _ancestors_ordered(edges, obj.code)
        own_codes = {a.code.lower() for a in index.attrs_of(obj)}
        grouped: dict[str, list[tuple[str, OntologyAttributeDef]]] = defaultdict(list)
        for ancestor_code in ancestors:
            ancestor_obj = index.by_code.get(ancestor_code.lower())
            if not ancestor_obj or ancestor_obj.id == obj.id:
                continue
            for attr in index.attrs_of(ancestor_obj):
                if attr.code.lower() in own_codes:
                    continue
                grouped[attr.code.lower()].append((ancestor_obj.code, attr))
        for _lower_code, items in grouped.items():
            types = [a.data_type or "string" for _, a in items]
            incompatible = any(
                not _type_compatible(types[i], types[j])
                for i in range(len(types))
                for j in range(i + 1, len(types))
            )
            if incompatible:
                conflicts = [
                    {"object_code": code, "data_type": attr.data_type}
                    for code, attr in items
                ]
                raise _invalid(
                    f"对象 {obj.code} 继承的属性 {items[0][1].code} 在多父间类型不兼容",
                    details={
                        "field": "subClassOf",
                        "code": items[0][1].code,
                        "reason": "attribute_type_conflict",
                        "conflicts": conflicts,
                    },
                    key="err.ontology.parent_attr_conflict",
                )


async def _load_index_for_session(
    session, tenant_id: str, knowledge_base_id: str,
) -> _DefinitionIndex:
    objects = await OntologyObjectDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    attributes = await OntologyAttributeDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    relations = await OntologyRelationDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    return _DefinitionIndex(objects, attributes, relations)


def _resolve_object_attr(
    index: _DefinitionIndex, object_code: str, attribute_code: str,
) -> tuple[OntologyObjectDef, OntologyAttributeDef]:
    obj = index.resolve_entity(object_code)
    if obj is None:
        raise _not_found("对象", object_code, {"object_code": object_code})
    attr = next(
        (
            a for a in index.attrs_of(obj)
            if a.code.lower() == _clean(attribute_code).lower()
        ),
        None,
    )
    if attr is None:
        raise _not_found(
            "属性", attribute_code,
            {"object_code": object_code, "attribute_code": attribute_code},
        )
    return obj, attr


# ── 关系校验辅助 ────────────────────────────────────────────────────────────


def _validate_relation_endpoints(
    index: _DefinitionIndex, codes: list[str], field_name: str,
) -> list[str]:
    if not codes:
        raise _invalid(
            f"{field_name} 不能为空",
            details={"field": field_name, "reason": "required"},
        )
    result: list[str] = []
    for raw in codes:
        text = _clean(raw)
        target = index.by_code.get(text.lower())
        if target is None:
            resolved = index.resolve_entity_code(text)
            target = index.by_code.get(resolved.lower()) if resolved else None
        if target is None:
            raise _invalid(
                f"关系端点对象不存在: {text}",
                details={"field": field_name, "code": text, "reason": "not_found"},
                key="err.ontology.relation_endpoint_missing",
            )
        result.append(target.code)
    return _dedupe_strings(result)


def _clear_relation_back_reference(rel, target_code: str) -> bool:
    """清理指向 target_code 的逆关系引用（真实 inverse_code 与 legacy 都清理）。"""
    target_lower = _clean(target_code).lower()
    if not target_lower:
        return False
    changed = False
    if _clean(rel.inverse_code).lower() == target_lower:
        rel.inverse_code = None
        changed = True
    extras = dict(rel.extras or {})
    if _clean(extras.get("legacy_inverse_of")).lower() == target_lower:
        extras.pop("legacy_inverse_of", None)
        rel.extras = extras
        changed = True
    return changed


def _validate_relation_inverse(
    index: _DefinitionIndex,
    relation_code: str,
    inverse_code: Optional[str],
    *,
    self_id: Optional[str] = None,
) -> Optional[str]:
    text = _clean(inverse_code)
    if not text:
        return None
    if text.lower() == relation_code.lower():
        raise _invalid(
            "关系不能把自己设为逆关系",
            details={"field": "inverse_code", "reason": "self"},
            key="err.ontology.inverse_of_self",
        )
    target = index.resolve_relation(text)
    if target is None:
        raise _invalid(
            f"逆关系必须是 KB 内已有关系编码: {text}",
            details={"field": "inverse_code", "relation_code": text, "reason": "not_found"},
            key="err.ontology.inverse_not_found",
        )
    if self_id and target.id == self_id:
        raise _invalid(
            "关系不能把自己设为逆关系",
            details={"field": "inverse_code", "reason": "self"},
            key="err.ontology.inverse_of_self",
        )
    if not target.enabled:
        raise _invalid(
            f"逆关系 {target.code} 未启用",
            details={
                "field": "inverse_code",
                "relation_code": target.code,
                "reason": "target_disabled",
            },
            key="err.ontology.inverse_target_disabled",
        )
    # 目标关系可能同时带真实 inverse_code 与默认本体遗留的 legacy_inverse_of，
    # 两者都视为已声明的逆关系引用，任意一个指向第三方都构成冲突。
    target_references = [
        _clean(target.inverse_code),
        _clean((target.extras or {}).get("legacy_inverse_of")),
    ]
    for target_inverse in target_references:
        if target_inverse and target_inverse.lower() != relation_code.lower():
            raise _invalid(
                f"关系 {target.code} 的逆关系已指向 {target_inverse}",
                details={
                    "field": "inverse_code",
                    "relation_code": target.code,
                    "conflict_with": target_inverse,
                },
                key="err.ontology.inverse_of_conflict",
            )
    return target.code


def _validate_relation_payload(
    index: _DefinitionIndex,
    data: dict,
    *,
    existing: Optional[OntologyRelationDef] = None,
    self_code: str,
    default_sort_order: int = 0,
) -> dict:
    if existing is not None:
        code = existing.code
    else:
        code = _require_code(data.get("code"), "code")
        if not self_code:
            self_code = code

    if "name" in data:
        name = _require_text(data.get("name"), "name")
    elif existing is not None:
        name = existing.name
    else:
        name = _require_text(data.get("name"), "name")

    if "description" in data:
        description = _optional_text(data.get("description"), "description")
    elif existing is not None:
        description = existing.description or ""
    else:
        description = ""

    if "source_codes" in data:
        source_codes = _validate_relation_endpoints(
            index, _string_list(data.get("source_codes"), "source_codes", allow_empty=False),
            "source_codes",
        )
    elif existing is not None:
        source_codes = _validate_relation_endpoints(
            index, list(existing.source_codes or []), "source_codes",
        )
    else:
        raise _invalid(
            "source_codes 不能为空",
            details={"field": "source_codes", "reason": "required"},
        )

    if "target_codes" in data:
        target_codes = _validate_relation_endpoints(
            index, _string_list(data.get("target_codes"), "target_codes", allow_empty=False),
            "target_codes",
        )
    elif existing is not None:
        target_codes = _validate_relation_endpoints(
            index, list(existing.target_codes or []), "target_codes",
        )
    else:
        raise _invalid(
            "target_codes 不能为空",
            details={"field": "target_codes", "reason": "required"},
        )

    if "cardinality" in data:
        raw_card = _clean(data.get("cardinality")).lower()
        cardinality = _CARDINALITY_ALIASES.get(raw_card)
        if cardinality is None:
            raise _invalid(
                f"关系基数不合法: {raw_card}",
                details={"field": "cardinality", "value": raw_card, "reason": "invalid_cardinality"},
                key="err.ontology.invalid_cardinality",
                params={"name": self_code, "cardinality": raw_card},
            )
    elif existing is not None:
        cardinality = existing.cardinality or "custom"
    else:
        cardinality = "custom"

    inverse_key_present = "inverse_code" in data
    if inverse_key_present:
        raw_inverse = data.get("inverse_code")
        if raw_inverse is not None and not isinstance(raw_inverse, str):
            raise _invalid(
                "inverse_code 必须是字符串或 null",
                details={"field": "inverse_code", "reason": "invalid_type"},
            )
        inverse_value = _clean(raw_inverse) or None
    else:
        inverse_value = existing.inverse_code if existing is not None else None
    inverse_code = _validate_relation_inverse(
        index, code, inverse_value, self_id=existing.id if existing is not None else None,
    ) if inverse_value else None

    if "enabled" in data:
        enabled = _bool_value(data.get("enabled"), "enabled")
    elif existing is not None:
        enabled = bool(existing.enabled)
    else:
        enabled = True

    if existing is not None and existing.enabled and not enabled:
        referencing = sorted({
            other.code for other in index.relations
            if other.id != existing.id
            and (
                _clean(other.inverse_code).lower() == code.lower()
                or _clean((other.extras or {}).get("legacy_inverse_of")).lower()
                == code.lower()
            )
        })
        if referencing:
            raise _conflict(
                f"关系 {code} 正被其它关系的逆关系引用，无法停用",
                details={
                    "field": "inverse_code",
                    "referencing_relation_codes": referencing,
                },
                key="err.ontology.relation_inverse_referenced",
                params={"relation_code": code},
            )

    if "sort_order" in data:
        sort_order = _int_value(data.get("sort_order"), "sort_order")
    elif existing is not None:
        sort_order = int(existing.sort_order or 0)
    else:
        sort_order = int(default_sort_order)

    extras = dict(existing.extras or {}) if existing is not None else {}
    # 前端编辑关系时固定回传 inverse_code: null；不能据此清掉默认本体的虚拟
    # 逆关系（legacy_inverse_of），只有真正设置了新的 inverse_code 才替换旧 legacy。
    if inverse_key_present and inverse_code:
        extras.pop("legacy_inverse_of", None)
    return {
        "code": code,
        "name": name,
        "description": description,
        "source_codes": source_codes,
        "target_codes": target_codes,
        "cardinality": cardinality,
        "inverse_code": inverse_code,
        "enabled": enabled,
        "sort_order": sort_order,
        "extras": extras,
    }


async def _relation_counts(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    relation_code: Optional[str] = None,
) -> tuple[dict[str, int], dict[str, int]]:
    constraints = await OntologyConstraintDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    axiom_rows = await OntologyDefinitionAuxRepository(session).list_axioms(
        tenant_id, knowledge_base_id,
    )
    axiom_counts: dict[str, int] = defaultdict(int)
    for row in axiom_rows:
        axiom = _axiom_row_to_dict(row)
        rel_codes = {
            ref_lower for kind, ref_lower, _owner in _axiom_refs(axiom)
            if kind == "relation"
        }
        for code in rel_codes:
            if relation_code is None or code == relation_code.lower():
                axiom_counts[code] += 1
    constraint_counts: dict[str, int] = defaultdict(int)
    for constraint in constraints:
        if constraint.target_type != CONSTRAINT_TARGET_RELATION:
            continue
        for target in constraint.targets or []:
            code = _clean(target).lower()
            if relation_code is None or code == relation_code.lower():
                constraint_counts[code] += 1
    return axiom_counts, constraint_counts


async def _relation_disable_warnings(
    session, tenant_id: str, knowledge_base_id: str, relation_code: str,
) -> list[dict]:
    constraints = await OntologyConstraintDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    rel_lower = relation_code.lower()
    names = [
        c.name for c in constraints
        if c.target_type == CONSTRAINT_TARGET_RELATION
        and rel_lower in {_clean(t).lower() for t in (c.targets or [])}
    ]
    if not names:
        return []
    return [{
        "code": "constraint_target_disabled",
        "constraint_names": sorted(names),
    }]


# ── 约束校验辅助 ────────────────────────────────────────────────────────────


def _validate_constraint_payload_data(
    index: _DefinitionIndex,
    constraints: list[OntologyConstraintDef],
    data: dict,
    *,
    existing: Optional[OntologyConstraintDef] = None,
) -> dict:
    if "name" in data:
        name = _require_text(data.get("name"), "name")
    elif existing is not None:
        name = existing.name
    else:
        name = _require_text(data.get("name"), "name")
    if any(
        c.name == name and (existing is None or c.id != existing.id)
        for c in constraints
    ):
        raise _invalid(
            f"约束名称重复: {name}",
            details={"field": "name", "value": name, "reason": "duplicate"},
            key="err.ontology.constraint_name_duplicate",
            params={"name": name},
        )

    if "target_type" in data:
        raw_target_type = data.get("target_type")
    elif existing is not None:
        raw_target_type = existing.target_type
    else:
        raw_target_type = None
    if raw_target_type is None or not _clean(raw_target_type):
        raise _invalid(
            "target_type 不能为空",
            details={"field": "target_type", "reason": "required"},
        )
    target_type = normalize_constraint_target_type(raw_target_type)
    if target_type is None:
        raise _invalid(
            f"约束目标类型不合法: {raw_target_type}",
            details={
                "field": "target_type",
                "value": str(raw_target_type),
                "reason": "invalid_target_type",
            },
            key="err.ontology.invalid_constraint_target",
            params={"name": name, "target_type": str(raw_target_type)},
        )

    if "targets" in data:
        raw_targets = _string_list(
            data.get("targets"), "targets", allow_empty=False,
        )
    elif existing is not None:
        raw_targets = list(existing.targets or [])
    else:
        raw_targets = []
    if not raw_targets:
        raise _invalid(
            "targets 不能为空",
            details={"field": "targets", "reason": "required"},
        )
    canonical_targets: list[str] = []
    for raw_target in raw_targets:
        if target_type == CONSTRAINT_TARGET_OBJECT:
            obj_code = index.resolve_entity_code(raw_target)
            if not obj_code:
                raise _invalid(
                    f"约束目标对象不存在: {raw_target}",
                    details={
                        "field": "targets", "target": raw_target,
                        "reason": "not_found",
                    },
                    key="err.ontology.constraint_target_missing",
                    params={"target_code": raw_target},
                )
            canonical_targets.append(obj_code)
        elif target_type == CONSTRAINT_TARGET_ATTRIBUTE:
            attr = index.resolve_attr_ref(raw_target)
            owner = index.owner_of(attr) if attr else None
            if attr is None or owner is None:
                raise _invalid(
                    f"约束目标属性不存在: {raw_target}",
                    details={
                        "field": "targets", "target": raw_target,
                        "reason": "not_found",
                    },
                    key="err.ontology.constraint_target_missing",
                    params={"target_code": raw_target},
                )
            canonical_targets.append(f"{owner.code}.{attr.code}")
        else:
            rel = index.resolve_relation(raw_target)
            if rel is None:
                raise _invalid(
                    f"约束目标关系不存在: {raw_target}",
                    details={
                        "field": "targets", "target": raw_target,
                        "reason": "not_found",
                    },
                    key="err.ontology.constraint_target_missing",
                    params={"target_code": raw_target},
                )
            canonical_targets.append(rel.code)
    targets = _dedupe_strings(canonical_targets)

    if "constraint_type" in data:
        raw_constraint_type = data.get("constraint_type")
    elif existing is not None:
        raw_constraint_type = existing.constraint_type
    else:
        raw_constraint_type = None
    if raw_constraint_type is None or not _clean(raw_constraint_type):
        raise _invalid(
            "constraint_type 不能为空",
            details={"field": "constraint_type", "reason": "required"},
        )
    constraint_type = normalize_constraint_type(raw_constraint_type)
    if constraint_type is None:
        raise _invalid(
            f"约束类型不合法: {raw_constraint_type}",
            details={
                "field": "constraint_type",
                "value": str(raw_constraint_type),
                "reason": "invalid_type",
            },
            key="err.ontology.invalid_constraint_type",
        )

    expression_provided = "expression" in data
    if expression_provided:
        expression = _optional_text(data.get("expression"), "expression")
    elif existing is not None:
        expression = existing.expression or ""
    else:
        expression = ""
    if existing is not None:
        old_type = normalize_constraint_type(existing.constraint_type) or _clean(
            existing.constraint_type
        )
        if constraint_type != old_type:
            old_expression = _optional_text(existing.expression or "", "expression")
            # 切换约束类型时，前端表单常把旧类型自动表达式（如 required(...)）原样回填；
            # 缺省或仍是旧表达式时一律丢弃，按新类型重新生成默认表达式或触发必填校验，
            # 避免 required(...) 被带进 value_range 等类型后静默失效。
            if (
                not expression_provided
                or not expression
                or expression.strip() == old_expression.strip()
            ):
                expression = ""
    if "suggestion" in data:
        suggestion = _optional_text(data.get("suggestion"), "suggestion")
    elif existing is not None:
        suggestion = existing.suggestion or ""
    else:
        suggestion = ""

    _validate_constraint_combination(
        name, target_type, targets, constraint_type, expression,
    )
    # 自动补全默认表达式（required / unique / mutually_exclusive）
    if not expression:
        expression = _default_constraint_expression(constraint_type, targets)

    if "status" in data:
        raw_status = data.get("status")
        if raw_status is None or _clean(raw_status) == "":
            status = DEFINITION_STATUS_ACTIVE
        else:
            status = _normalize_status(
                raw_status, "status", default=DEFINITION_STATUS_ACTIVE,
            )
    elif existing is not None:
        status = existing.status or DEFINITION_STATUS_ACTIVE
    else:
        status = DEFINITION_STATUS_ACTIVE

    extras = dict(existing.extras or {}) if existing is not None else {}
    # 新界面保存后清掉旧兼容键（legacy_constraint_type / 旧 enabled）。
    extras.pop("legacy_constraint_type", None)
    extras.pop("enabled", None)
    if "target_label" in data and _clean(data.get("target_label")):
        extras["target_label"] = _clean(data.get("target_label"))
    elif "targets" in data:
        # 目标变更但未带新标签时清掉旧标签，避免详情显示过期目标名。
        extras.pop("target_label", None)

    return {
        "name": name,
        "target_type": target_type,
        "targets": targets,
        "constraint_type": constraint_type,
        "status": status,
        "expression": expression,
        "suggestion": suggestion,
        "extras": extras,
    }


def _validate_constraint_combination(
    name: str, target_type: str, targets: list[str],
    constraint_type: str, expression: str,
) -> None:
    if target_type not in (CONSTRAINT_TARGET_OBJECT, CONSTRAINT_TARGET_ATTRIBUTE, CONSTRAINT_TARGET_RELATION):
        raise _invalid(
            f"约束目标类型不合法: {name}={target_type}",
            details={"field": "target_type", "constraint_type": constraint_type},
            key="err.ontology.invalid_constraint_target",
            params={"name": name, "target_type": target_type},
        )
    allowed = {
        CONSTRAINT_TYPE_REQUIRED: ({CONSTRAINT_TARGET_ATTRIBUTE}, 1, 1),
        CONSTRAINT_TYPE_UNIQUE: ({CONSTRAINT_TARGET_ATTRIBUTE, CONSTRAINT_TARGET_RELATION}, 1, 1),
        CONSTRAINT_TYPE_VALUE_RANGE: ({CONSTRAINT_TARGET_ATTRIBUTE}, 1, 1),
        CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE: ({CONSTRAINT_TARGET_OBJECT}, 2, None),
        CONSTRAINT_TYPE_CUSTOM: (
            {CONSTRAINT_TARGET_OBJECT, CONSTRAINT_TARGET_ATTRIBUTE, CONSTRAINT_TARGET_RELATION},
            1, None,
        ),
        CONSTRAINT_TYPE_CARDINALITY: ({CONSTRAINT_TARGET_RELATION}, 1, 1),
        CONSTRAINT_TYPE_RELATION_VALIDITY: ({CONSTRAINT_TARGET_RELATION}, 1, None),
        CONSTRAINT_TYPE_ENUM: ({CONSTRAINT_TARGET_ATTRIBUTE}, 1, 1),
    }
    rule = allowed.get(constraint_type)
    if rule is None:
        raise _invalid(
            f"约束类型不合法: {constraint_type}",
            details={"field": "constraint_type", "value": constraint_type},
            key="err.ontology.invalid_constraint_type",
        )
    allowed_target_types, min_count, max_count = rule
    if target_type not in allowed_target_types:
        raise _invalid(
            f"约束 {name} 的 target_type 与 constraint_type 不匹配",
            details={
                "field": "target_type",
                "constraint_type": constraint_type,
                "target_type": target_type,
                "reason": "type_mismatch",
            },
            key="err.ontology.constraint_type_mismatch",
        )
    if len(targets) < min_count or (max_count is not None and len(targets) > max_count):
        raise _invalid(
            f"约束 {name} 的 targets 数量不合法",
            details={
                "field": "targets",
                "constraint_type": constraint_type,
                "count": len(targets),
                "min": min_count,
                "max": max_count,
                "reason": "invalid_targets_count",
            },
            key="err.ontology.constraint_targets_count",
        )
    requires_expression = constraint_type in {
        CONSTRAINT_TYPE_VALUE_RANGE, CONSTRAINT_TYPE_CUSTOM, CONSTRAINT_TYPE_CARDINALITY,
    }
    if requires_expression and not expression:
        raise _invalid(
            f"约束 {name} 必须填写 expression",
            details={
                "field": "expression",
                "constraint_type": constraint_type,
                "reason": "expression_required",
            },
            key="err.ontology.constraint_expression_required",
        )


def _default_constraint_expression(constraint_type: str, targets: list[str]) -> str:
    if constraint_type == CONSTRAINT_TYPE_REQUIRED:
        return f"required({targets[0]})"
    if constraint_type == CONSTRAINT_TYPE_UNIQUE:
        return f"unique({targets[0]})"
    if constraint_type == CONSTRAINT_TYPE_MUTUALLY_EXCLUSIVE:
        return f"mutually_exclusive({', '.join(targets)})"
    return ""


# ── 删除影响面计划 / 执行 ────────────────────────────────────────────────────


def _empty_impact(target: dict) -> tuple[dict, dict]:
    impact = {
        "target": target,
        "to_delete": {
            "attributes": [],
            "relations": [],
            "constraints": [],
            "axioms": [],
            "rules": [],
        },
        "to_update": {
            "parent_references": [],
            "relation_endpoints": [],
            "inverse_references": [],
        },
        "summary": {
            "attributes_deleted": 0,
            "relations_deleted": 0,
            "relations_updated": 0,
            "constraints_deleted": 0,
            "axioms_deleted": 0,
            "rules_deleted": 0,
            "parent_references_removed": 0,
            "inverse_references_cleared": 0,
        },
    }
    plan = {
        "kind": "",
        "obj": None,
        "attribute": None,
        "relation": None,
        "attributes": [],
        "relations_delete": [],
        "relations_update": [],
        "inverse_entries": [],
        "parent_updates": [],
        "constraints": [],
        "axioms": [],
        "rules": [],
        "impact": impact,
    }
    return impact, plan


async def _build_object_delete_plan(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    index: _DefinitionIndex,
    obj: OntologyObjectDef,
    service=None,
) -> tuple[dict, dict]:
    target = {
        "resource_type": "object",
        "code": obj.code,
        "name": obj.name,
    }
    impact, plan = _empty_impact(target)
    plan["kind"] = "object"
    plan["obj"] = obj
    obj_lower = obj.code.lower()
    own_attrs = index.attrs_of(obj)
    plan["attributes"] = own_attrs

    constraints = await OntologyConstraintDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    aux = OntologyDefinitionAuxRepository(session)
    axiom_rows = await aux.list_axioms(tenant_id, knowledge_base_id)
    rule_rows = await aux.list_rules(tenant_id, knowledge_base_id)
    attribute_types = index.attribute_types()

    # 1) 关系端点移除 / 整条删除
    endpoint_entries: list[dict] = []
    for rel in index.relations:
        sources = list(rel.source_codes or [])
        targets = list(rel.target_codes or [])
        src_changed = any(_clean(c).lower() == obj_lower for c in sources)
        tgt_changed = any(_clean(c).lower() == obj_lower for c in targets)
        if not src_changed and not tgt_changed:
            continue
        new_sources = [c for c in sources if _clean(c).lower() != obj_lower]
        new_targets = [c for c in targets if _clean(c).lower() != obj_lower]
        if not new_sources or not new_targets:
            plan["relations_delete"].append(rel)
            impact["to_delete"]["relations"].append({
                "id": rel.id,
                "code": rel.code,
                "name": rel.name,
                "reason": "no_endpoints_left",
            })
            continue
        updates = []
        if src_changed:
            endpoint_entries.append({
                "id": rel.id,
                "code": rel.code,
                "field": "source_codes",
                "removed_code": obj.code,
            })
            updates.append(("source_codes", new_sources))
        if tgt_changed:
            endpoint_entries.append({
                "id": rel.id,
                "code": rel.code,
                "field": "target_codes",
                "removed_code": obj.code,
            })
            updates.append(("target_codes", new_targets))
        plan["relations_update"].append((rel, updates))

    deleted_rel_codes = {_clean(r.code).lower() for r in plan["relations_delete"]}
    deleted_rel_ids = {r.id for r in plan["relations_delete"]}

    # 2) 逆关系引用清理（含库存虚拟逆名）
    for rel in index.relations:
        if rel.id in deleted_rel_ids:
            continue
        inverse = _clean(rel.inverse_code)
        legacy = _clean((rel.extras or {}).get("legacy_inverse_of"))
        ref = inverse if inverse and inverse.lower() in deleted_rel_codes else (
            legacy if legacy and legacy.lower() in deleted_rel_codes else ""
        )
        if ref:
            plan["inverse_entries"].append((rel, ref))
            impact["to_update"]["inverse_references"].append({
                "id": rel.id,
                "code": rel.code,
                "inverse_code": ref,
            })

    # 3) 其它对象的父属性引用清理（对象父类字段已移除）
    for attr in index.attributes:
        owner = index.owner_of(attr)
        if owner is None or owner.id == obj.id:
            continue
        refs = list(attr.parent_attributes or [])
        removed = [r for r in refs if _clean(r).lower().startswith(obj_lower + ".")]
        if not removed:
            continue
        keep = [r for r in refs if r not in removed]
        plan["parent_updates"].append(("attribute", attr, keep))
        for ref in removed:
            impact["to_update"]["parent_references"].append({
                "object_code": owner.code,
                "attribute_code": attr.code,
                "parent_code": ref,
                "parent_attribute": ref,
            })

    # 4) 约束（目标命中对象 / 其属性 / 被删关系）
    for constraint in constraints:
        targets = [_clean(t) for t in (constraint.targets or [])]
        matched = False
        if constraint.target_type == CONSTRAINT_TARGET_OBJECT:
            matched = any(t.lower() == obj_lower for t in targets)
        elif constraint.target_type == CONSTRAINT_TARGET_ATTRIBUTE:
            matched = any(t.lower().startswith(obj_lower + ".") for t in targets)
        elif constraint.target_type == CONSTRAINT_TARGET_RELATION:
            matched = any(t.lower() in deleted_rel_codes for t in targets)
        if matched:
            plan["constraints"].append(constraint)
            impact["to_delete"]["constraints"].append({
                "id": constraint.id,
                "name": constraint.name,
                "targets": targets,
                "reason": "target_deleted",
            })

    # 5) 公理
    for row in axiom_rows:
        axiom = _axiom_row_to_dict(row)
        if _axiom_matches_object(axiom, obj_lower, deleted_rel_codes):
            plan["axioms"].append(row)
            impact["to_delete"]["axioms"].append({
                "axiom_key": row.axiom_key,
                "kind": row.kind,
                "expression": _render_axiom_expr(axiom, attribute_types),
                "reason": "ref_deleted",
            })

    # 6) 推理规则（关系编码 / 对象类型编码；任意 status）
    for rule in rule_rows:
        type_codes, rel_codes = _rule_refs(rule)
        relation_hit = bool(rel_codes & deleted_rel_codes)
        type_hit = obj_lower in type_codes
        if not relation_hit and not type_hit:
            continue
        plan["rules"].append(rule)
        impact["to_delete"]["rules"].append({
            "rule_key": rule.rule_key,
            "name": rule.name,
            "reason": "relation_deleted" if relation_hit else "type_deleted",
        })

    impact["to_delete"]["attributes"] = [
        {"id": a.id, "code": a.code, "name": a.name} for a in own_attrs
    ]
    impact["to_update"]["relation_endpoints"] = endpoint_entries
    summary = impact["summary"]
    summary["attributes_deleted"] = len(own_attrs)
    summary["relations_deleted"] = len(plan["relations_delete"])
    summary["relations_updated"] = len({
        rel.id for rel, _updates in plan["relations_update"]
    })
    summary["constraints_deleted"] = len(plan["constraints"])
    summary["axioms_deleted"] = len(plan["axioms"])
    summary["rules_deleted"] = len(plan["rules"])
    summary["parent_references_removed"] = len(impact["to_update"]["parent_references"])
    summary["inverse_references_cleared"] = len(impact["to_update"]["inverse_references"])
    return impact, plan


async def _build_attribute_delete_plan(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    index: _DefinitionIndex,
    obj: OntologyObjectDef,
    attr: OntologyAttributeDef,
) -> tuple[dict, dict]:
    target = {
        "resource_type": "attribute",
        "code": attr.code,
        "name": attr.name,
        "object_code": obj.code,
        "object_name": obj.name,
    }
    impact, plan = _empty_impact(target)
    plan["kind"] = "attribute"
    plan["obj"] = obj
    plan["attribute"] = attr
    obj_lower = obj.code.lower()
    attr_lower = attr.code.lower()
    full_ref = f"{obj_lower}.{attr_lower}"

    constraints = await OntologyConstraintDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    aux = OntologyDefinitionAuxRepository(session)
    axiom_rows = await aux.list_axioms(tenant_id, knowledge_base_id)
    attribute_types = index.attribute_types()

    for other in index.attributes:
        if other.id == attr.id:
            continue
        owner = index.owner_of(other)
        if owner is None:
            continue
        refs = list(other.parent_attributes or [])
        removed = [r for r in refs if _clean(r).lower() == full_ref]
        if not removed:
            continue
        keep = [r for r in refs if r not in removed]
        plan["parent_updates"].append(("attribute", other, keep))
        for ref in removed:
            impact["to_update"]["parent_references"].append({
                "object_code": owner.code,
                "attribute_code": other.code,
                "parent_code": ref,
                "parent_attribute": ref,
            })

    for constraint in constraints:
        if constraint.target_type != CONSTRAINT_TARGET_ATTRIBUTE:
            continue
        targets = [_clean(t) for t in (constraint.targets or [])]
        if any(t.lower() == full_ref for t in targets):
            plan["constraints"].append(constraint)
            impact["to_delete"]["constraints"].append({
                "id": constraint.id,
                "name": constraint.name,
                "targets": targets,
                "reason": "target_deleted",
            })

    for row in axiom_rows:
        axiom = _axiom_row_to_dict(row)
        if _axiom_matches_attribute(axiom, obj_lower, attr_lower):
            plan["axioms"].append(row)
            impact["to_delete"]["axioms"].append({
                "axiom_key": row.axiom_key,
                "kind": row.kind,
                "expression": _render_axiom_expr(axiom, attribute_types),
                "reason": "ref_deleted",
            })

    summary = impact["summary"]
    summary["attributes_deleted"] = 1
    summary["constraints_deleted"] = len(plan["constraints"])
    summary["axioms_deleted"] = len(plan["axioms"])
    summary["parent_references_removed"] = len(impact["to_update"]["parent_references"])
    return impact, plan


async def _build_relation_delete_plan(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    index: _DefinitionIndex,
    rel: OntologyRelationDef,
) -> tuple[dict, dict]:
    target = {
        "resource_type": "relation",
        "code": rel.code,
        "name": rel.name,
    }
    impact, plan = _empty_impact(target)
    plan["kind"] = "relation"
    plan["relation"] = rel
    rel_lower = rel.code.lower()

    constraints = await OntologyConstraintDefRepository(session).list_by_kb(
        tenant_id, knowledge_base_id,
    )
    aux = OntologyDefinitionAuxRepository(session)
    axiom_rows = await aux.list_axioms(tenant_id, knowledge_base_id)
    rule_rows = await aux.list_rules(tenant_id, knowledge_base_id)
    attribute_types = index.attribute_types()

    for other in index.relations:
        if other.id == rel.id:
            continue
        inverse = _clean(other.inverse_code)
        legacy = _clean((other.extras or {}).get("legacy_inverse_of"))
        ref = inverse if inverse and inverse.lower() == rel_lower else (
            legacy if legacy and legacy.lower() == rel_lower else ""
        )
        if ref:
            plan["inverse_entries"].append((other, ref))
            impact["to_update"]["inverse_references"].append({
                "id": other.id,
                "code": other.code,
                "inverse_code": ref,
            })

    for constraint in constraints:
        if constraint.target_type != CONSTRAINT_TARGET_RELATION:
            continue
        targets = [_clean(t) for t in (constraint.targets or [])]
        if any(t.lower() == rel_lower for t in targets):
            plan["constraints"].append(constraint)
            impact["to_delete"]["constraints"].append({
                "id": constraint.id,
                "name": constraint.name,
                "targets": targets,
                "reason": "target_deleted",
            })

    for row in axiom_rows:
        axiom = _axiom_row_to_dict(row)
        if _axiom_matches_relation(axiom, rel_lower):
            plan["axioms"].append(row)
            impact["to_delete"]["axioms"].append({
                "axiom_key": row.axiom_key,
                "kind": row.kind,
                "expression": _render_axiom_expr(axiom, attribute_types),
                "reason": "ref_deleted",
            })

    for rule in rule_rows:
        _type_codes, rel_codes = _rule_refs(rule)
        if rel_lower not in rel_codes:
            continue
        plan["rules"].append(rule)
        impact["to_delete"]["rules"].append({
            "rule_key": rule.rule_key,
            "name": rule.name,
            "reason": "relation_deleted",
        })

    summary = impact["summary"]
    summary["relations_deleted"] = 1
    summary["constraints_deleted"] = len(plan["constraints"])
    summary["axioms_deleted"] = len(plan["axioms"])
    summary["rules_deleted"] = len(plan["rules"])
    summary["inverse_references_cleared"] = len(impact["to_update"]["inverse_references"])
    return impact, plan


async def _apply_delete_plan(session, plan: dict, user_id: Optional[str]) -> None:
    kind = plan["kind"]
    if kind == "object":
        obj = plan["obj"]
        obj.is_deleted = 1
        obj.updated_by = user_id
        for attr in plan["attributes"]:
            attr.is_deleted = 1
            attr.updated_by = user_id
        for rel in plan["relations_delete"]:
            rel.is_deleted = 1
            rel.updated_by = user_id
        for rel, updates in plan["relations_update"]:
            for field_name, codes in updates:
                setattr(rel, field_name, codes)
            rel.updated_by = user_id
    elif kind == "attribute":
        attr = plan["attribute"]
        attr.is_deleted = 1
        attr.updated_by = user_id
    elif kind == "relation":
        rel = plan["relation"]
        rel.is_deleted = 1
        rel.updated_by = user_id

    for rel, old_inverse in plan["inverse_entries"]:
        if _clean(rel.inverse_code).lower() == _clean(old_inverse).lower():
            rel.inverse_code = None
        extras = dict(rel.extras or {})
        if _clean(extras.get("legacy_inverse_of")).lower() == _clean(old_inverse).lower():
            extras.pop("legacy_inverse_of", None)
            rel.extras = extras
        rel.updated_by = user_id
    for entry_kind, row, new_refs in plan["parent_updates"]:
        if entry_kind == "attribute":
            row.parent_attributes = new_refs
            row.updated_by = user_id
    for constraint in plan["constraints"]:
        constraint.is_deleted = 1
        constraint.updated_by = user_id
    for axiom in plan["axioms"]:
        axiom.is_deleted = 1
        axiom.updated_by = user_id
    for rule in plan["rules"]:
        rule.is_deleted = 1
        rule.updated_by = user_id
    await session.flush()


async def _cascade_delete_attribute(
    session,
    tenant_id: str,
    knowledge_base_id: str,
    object_code: str,
    attribute_code: str,
    *,
    user_id: Optional[str] = None,
) -> None:
    index = await _load_index_for_session(session, tenant_id, knowledge_base_id)
    obj, attr = _resolve_object_attr(index, object_code, attribute_code)
    _impact, plan = await _build_attribute_delete_plan(
        session, tenant_id, knowledge_base_id, index, obj, attr,
    )
    await _apply_delete_plan(session, plan, user_id)
    await session.flush()


__all__ = ["OntologyDefinitionService"]
