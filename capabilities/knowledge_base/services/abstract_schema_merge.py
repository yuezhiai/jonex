#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""抽象 schema 模块级合并（纯函数，无 IO）。

设计口径：
- 每个条目以 ``module_id``（兼容 ``module``）标识归属；空 = 外部条目，不可动；
- 只增不删：本模块上次存在、本次缺失的条目转 ``status='deprecated'`` 并保留；
- 同名条目属于其他模块时，``adopt=False`` 只报 conflict 不修改，``adopt=True`` 转移归属；
- 其他模块条目、外部 landing、metrics/tools 原样保留。
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any, Optional

from .concept_expansion import normalize_schema


@dataclass
class MergeResult:
    schema: dict
    summary: dict
    changes: list[dict] = field(default_factory=list)
    deprecated: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)


def _module_of(entry: Any) -> str:
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("module_id") or entry.get("module") or "").strip()


def _set_module(entry: dict, module_id: str) -> None:
    entry["module_id"] = module_id
    entry.pop("module", None)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _union_list(existing: Any, incoming: Any) -> list:
    result: list = []
    seen: set[str] = set()
    for item in [*(existing or []), *(incoming or [])]:
        key = _canonical(item)
        if key in seen:
            continue
        seen.add(key)
        result.append(copy.deepcopy(item))
    return result


def _union_strings(existing: Any, incoming: Any) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in [*(existing or []), *(incoming or [])]:
        value = str(item).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


def _merge_attributes(existing: Any, incoming: Any) -> list[dict]:
    result = copy.deepcopy([a for a in (existing or []) if isinstance(a, dict)])
    by_name = {
        str(a.get("name")): idx for idx, a in enumerate(result) if a.get("name")
    }
    for raw in incoming or []:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        name = str(raw["name"])
        if name not in by_name:
            by_name[name] = len(result)
            result.append(copy.deepcopy(raw))
            continue
        idx = by_name[name]
        current = result[idx]
        merged = copy.deepcopy(current)
        for key, value in raw.items():
            if key == "sources":
                merged["sources"] = _union_list(current.get("sources"), value)
            else:
                merged[key] = copy.deepcopy(value)
        merged["sources"] = merged.get("sources") or []
        result[idx] = merged
    return result


def _merge_entity(existing: dict, incoming: dict, module_id: str) -> dict:
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key == "attributes":
            continue
        if key == "sources":
            merged["sources"] = _union_list(existing.get("sources"), value)
        elif key == "aliases":
            merged["aliases"] = _union_strings(existing.get("aliases"), value)
        else:
            merged[key] = copy.deepcopy(value)
    merged["attributes"] = _merge_attributes(
        existing.get("attributes"), incoming.get("attributes"),
    )
    merged["sources"] = merged.get("sources") or []
    merged["aliases"] = merged.get("aliases") or []
    _set_module(merged, module_id)
    return merged


def _backing_key(item: Any) -> str:
    if not isinstance(item, dict):
        return _canonical(item)
    return "|".join(
        str(item.get(key) or "")
        for key in ("data_source_id", "relation_name", "source_column", "target_column")
    )


def _union_backings(existing: Any, incoming: Any) -> list:
    result: list = []
    seen: set[str] = set()
    for item in [*(existing or []), *(incoming or [])]:
        key = _backing_key(item)
        if key in seen:
            continue
        seen.add(key)
        result.append(copy.deepcopy(item))
    return result


def _merge_relation(existing: dict, incoming: dict, module_id: str) -> dict:
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key == "backings":
            continue
        if key == "aliases":
            merged["aliases"] = _union_strings(existing.get("aliases"), value)
        elif key in ("source_types", "target_types"):
            merged[key] = _union_strings(existing.get(key), value)
        else:
            merged[key] = copy.deepcopy(value)
    merged["backings"] = _union_backings(
        existing.get("backings"), incoming.get("backings"),
    )
    _set_module(merged, module_id)
    return merged


def merge_module(
    existing: dict,
    incoming: dict,
    *,
    module_id: str,
    adopt: bool = False,
) -> MergeResult:
    """模块作用域合并（纯函数，不读写数据库）。"""
    module_id = str(module_id or "").strip()
    existing_schema = copy.deepcopy(existing or {})
    incoming_schema = copy.deepcopy(incoming or {})
    schema: dict = {
        **existing_schema,
        "entities": copy.deepcopy(existing_schema.get("entities") or []),
        "relations": copy.deepcopy(existing_schema.get("relations") or []),
        "metrics": copy.deepcopy(existing_schema.get("metrics") or []),
    }
    for key in (
        "tools", "constraints", "prompt_hints", "classification",
        "axioms", "extensions", "disambiguation",
    ):
        if key in existing_schema:
            schema[key] = copy.deepcopy(existing_schema[key])

    summary = {
        "added": 0,
        "updated": 0,
        "deprecated": 0,
        "unchanged": 0,
        "conflicts": 0,
        "adopted": 0,
    }
    changes: list[dict] = []
    deprecated_items: list[dict] = []
    conflicts: list[dict] = []
    warnings: list[dict] = []

    def change(kind: str, name: str, action: str, module: str = module_id) -> None:
        changes.append({"kind": kind, "name": name, "change": action, "module": module})

    def conflict(kind: str, name: str, owner: str) -> None:
        summary["conflicts"] += 1
        conflicts.append({
            "kind": kind, "name": name, "existing_module": owner,
            "reason": "owned by another module",
        })
        change(kind, name, "conflict", owner)

    # ── entities ──
    def merge_entry_list(
        kind: str,
        existing_list: list[dict],
        incoming_list: list[dict],
        merge_fn,
        *,
        name_key: str = "name",
    ) -> list[dict]:
        result = copy.deepcopy(existing_list)
        index_by_name = {
            str(item.get(name_key)): idx
            for idx, item in enumerate(result)
            if isinstance(item, dict) and item.get(name_key)
        }
        incoming_names: set[str] = set()
        for raw in incoming_list:
            if not isinstance(raw, dict) or not raw.get(name_key):
                continue
            name = str(raw[name_key])
            incoming_names.add(name)
            if name not in index_by_name:
                added = copy.deepcopy(raw)
                _set_module(added, module_id)
                index_by_name[name] = len(result)
                result.append(added)
                summary["added"] += 1
                change(kind, name, "add")
                continue
            idx = index_by_name[name]
            current = result[idx]
            owner = _module_of(current)
            if owner not in ("", module_id):
                conflict(kind, name, owner)
                if not adopt:
                    continue
                updated = merge_fn(current, raw, module_id)
                result[idx] = updated
                summary["adopted"] += 1
                change(kind, name, "adopt")
                continue
            updated = merge_fn(current, raw, module_id)
            if _canonical(updated) != _canonical(current):
                result[idx] = updated
                summary["updated"] += 1
                change(kind, name, "update")
            else:
                summary["unchanged"] += 1
        for idx, item in enumerate(result):
            if not isinstance(item, dict):
                continue
            name = str(item.get(name_key) or "")
            if not name or name in incoming_names:
                continue
            if _module_of(item) != module_id:
                continue
            if item.get("status") == "deprecated":
                continue
            item = copy.deepcopy(item)
            item["status"] = "deprecated"
            result[idx] = item
            summary["deprecated"] += 1
            deprecated_items.append({"kind": kind, "name": name})
            change(kind, name, "deprecated")
        return result

    schema["entities"] = merge_entry_list(
        "entity", schema["entities"], incoming_schema.get("entities") or [], _merge_entity,
    )
    schema["relations"] = merge_entry_list(
        "relation", schema["relations"], incoming_schema.get("relations") or [], _merge_relation,
    )

    entity_by_name = {
        str(e.get("name")): e for e in schema["entities"] if isinstance(e, dict) and e.get("name")
    }
    relation_by_name = {
        str(r.get("name")): r for r in schema["relations"] if isinstance(r, dict) and r.get("name")
    }
    attr_owner: dict[str, str] = {}
    for entity in schema["entities"]:
        if not isinstance(entity, dict):
            continue
        for attr in entity.get("attributes") or []:
            if isinstance(attr, dict) and attr.get("name"):
                attr_owner[str(attr["name"])] = str(entity.get("name"))

    def entity_module_of(name: str) -> str:
        ent = entity_by_name.get(name)
        return _module_of(ent) if ent else ""

    def target_entity_name(entry: dict) -> str:
        target_type = str(entry.get("target_type") or "").strip().lower()
        code = str(entry.get("target_code") or "").strip()
        if target_type == "entity":
            return code
        if target_type == "attribute":
            return code.split(".", 1)[0] if "." in code else ""
        if target_type == "relation":
            rel = relation_by_name.get(code)
            if rel:
                # 关系归属沿用其 source 实体所在模块
                return str(rel.get("source") or "")
        return ""

    # ── constraints ──
    existing_constraints = copy.deepcopy(schema.get("constraints") or [])
    if isinstance(existing_constraints, list):
        incoming_constraints = [
            c for c in (incoming_schema.get("constraints") or []) if isinstance(c, dict)
        ]
        key_of = lambda c: str(c.get("id") or c.get("name") or "")
        c_map = {key_of(c): idx for idx, c in enumerate(existing_constraints) if key_of(c)}
        incoming_keys: set[str] = set()
        for raw in incoming_constraints:
            key = key_of(raw)
            if not key:
                continue
            incoming_keys.add(key)
            if key not in c_map:
                entry = copy.deepcopy(raw)
                _set_module(entry, entity_module_of(target_entity_name(entry)) or module_id)
                c_map[key] = len(existing_constraints)
                existing_constraints.append(entry)
                summary["added"] += 1
                change("constraint", key, "add")
                continue
            idx = c_map[key]
            current = existing_constraints[idx]
            owner = _module_of(current) or entity_module_of(target_entity_name(current))
            if owner not in ("", module_id):
                conflict("constraint", key, owner)
                if not adopt:
                    continue
                merged = copy.deepcopy(raw)
                _set_module(merged, module_id)
                existing_constraints[idx] = merged
                summary["adopted"] += 1
                change("constraint", key, "adopt")
                continue
            merged = copy.deepcopy(raw)
            _set_module(merged, module_id)
            if _canonical(merged) != _canonical(current):
                existing_constraints[idx] = merged
                summary["updated"] += 1
                change("constraint", key, "update")
            else:
                summary["unchanged"] += 1
        for idx, item in enumerate(existing_constraints):
            if not isinstance(item, dict):
                continue
            key = key_of(item)
            if not key or key in incoming_keys:
                continue
            owner = _module_of(item) or entity_module_of(target_entity_name(item))
            if owner != module_id:
                continue
            if item.get("status") == "deprecated":
                continue
            item = copy.deepcopy(item)
            item["status"] = "deprecated"
            existing_constraints[idx] = item
            summary["deprecated"] += 1
            deprecated_items.append({"kind": "constraint", "name": key})
            change("constraint", key, "deprecated")
        schema["constraints"] = existing_constraints

    # ── prompt_hints ──
    existing_hints = copy.deepcopy(schema.get("prompt_hints") or [])
    if isinstance(existing_hints, list):
        incoming_hints = [
            h for h in (incoming_schema.get("prompt_hints") or []) if isinstance(h, dict)
        ]
        key_of = lambda h: str(h.get("id") or h.get("name") or "")
        h_map = {key_of(h): idx for idx, h in enumerate(existing_hints) if key_of(h)}
        incoming_keys = set()
        for raw in incoming_hints:
            key = key_of(raw)
            if not key:
                continue
            incoming_keys.add(key)
            entry = copy.deepcopy(raw)
            _set_module(entry, entity_module_of(target_entity_name(entry)) or module_id)
            if key not in h_map:
                h_map[key] = len(existing_hints)
                existing_hints.append(entry)
                summary["added"] += 1
                change("prompt_hint", key, "add")
                continue
            idx = h_map[key]
            current = existing_hints[idx]
            owner = _module_of(current)
            if owner not in ("", module_id):
                conflict("prompt_hint", key, owner)
                if not adopt:
                    continue
                existing_hints[idx] = entry
                summary["adopted"] += 1
                change("prompt_hint", key, "adopt")
                continue
            if _canonical(entry) != _canonical(current):
                existing_hints[idx] = entry
                summary["updated"] += 1
                change("prompt_hint", key, "update")
            else:
                summary["unchanged"] += 1
        for idx, item in enumerate(existing_hints):
            if not isinstance(item, dict):
                continue
            key = key_of(item)
            if not key or key in incoming_keys:
                continue
            if _module_of(item) != module_id:
                continue
            if item.get("status") == "deprecated":
                continue
            item = copy.deepcopy(item)
            item["status"] = "deprecated"
            existing_hints[idx] = item
            summary["deprecated"] += 1
            deprecated_items.append({"kind": "prompt_hint", "name": key})
            change("prompt_hint", key, "deprecated")
        if existing_hints:
            schema["prompt_hints"] = existing_hints

    # ── axioms ──
    existing_axioms = copy.deepcopy(schema.get("axioms") or [])
    if isinstance(existing_axioms, list):
        incoming_axioms = [
            a for a in (incoming_schema.get("axioms") or []) if isinstance(a, dict)
        ]

        def axiom_key(a: dict) -> str:
            return str(a.get("axiom_key") or a.get("id") or _canonical(a))

        def axiom_owner(a: dict) -> str:
            subject = a.get("subject") or {}
            if not isinstance(subject, dict):
                return ""
            kind = str(subject.get("kind") or "")
            ref = str(subject.get("ref") or subject.get("id") or "")
            if kind == "entity":
                return entity_module_of(ref)
            if kind == "relation":
                rel = relation_by_name.get(ref)
                return _module_of(rel) if rel else ""
            if kind == "attribute":
                owner = str(subject.get("owner") or attr_owner.get(ref) or "")
                return entity_module_of(owner) if owner else ""
            return ""

        a_map = {axiom_key(a): idx for idx, a in enumerate(existing_axioms) if axiom_key(a)}
        incoming_keys = set()
        for raw in incoming_axioms:
            key = axiom_key(raw)
            if not key:
                continue
            incoming_keys.add(key)
            entry = copy.deepcopy(raw)
            _set_module(entry, axiom_owner(entry) or module_id)
            if key not in a_map:
                a_map[key] = len(existing_axioms)
                existing_axioms.append(entry)
                summary["added"] += 1
                change("axiom", key, "add")
                continue
            idx = a_map[key]
            current = existing_axioms[idx]
            owner = _module_of(current) or axiom_owner(current)
            if owner not in ("", module_id):
                conflict("axiom", key, owner)
                if not adopt:
                    continue
                existing_axioms[idx] = entry
                summary["adopted"] += 1
                change("axiom", key, "adopt")
                continue
            entry["module_id"] = module_id
            if _canonical(entry) != _canonical(current):
                existing_axioms[idx] = entry
                summary["updated"] += 1
                change("axiom", key, "update")
            else:
                summary["unchanged"] += 1
        for idx, item in enumerate(existing_axioms):
            if not isinstance(item, dict):
                continue
            key = axiom_key(item)
            if not key or key in incoming_keys:
                continue
            owner = _module_of(item) or axiom_owner(item)
            if owner != module_id:
                continue
            if item.get("status") == "deprecated":
                continue
            item = copy.deepcopy(item)
            item["status"] = "deprecated"
            existing_axioms[idx] = item
            summary["deprecated"] += 1
            deprecated_items.append({"kind": "axiom", "name": key})
            change("axiom", key, "deprecated")
        if existing_axioms:
            schema["axioms"] = existing_axioms

    # ── classification nodes ──
    def merge_classification(existing_cls: Any, incoming_cls: Any) -> Any:
        if not isinstance(incoming_cls, dict):
            return copy.deepcopy(existing_cls) if existing_cls is not None else None
        if not isinstance(existing_cls, dict):
            result = copy.deepcopy(incoming_cls)
            nodes = result.get("nodes")
            if isinstance(nodes, list):
                for node in nodes:
                    if isinstance(node, dict):
                        _set_module(node, module_id)
            return result
        result = copy.deepcopy(existing_cls)
        existing_nodes = [
            n for n in (result.get("nodes") or []) if isinstance(n, dict)
        ]
        incoming_nodes = [
            n for n in (incoming_cls.get("nodes") or []) if isinstance(n, dict)
        ]
        node_map = {str(n.get("id")): idx for idx, n in enumerate(existing_nodes) if n.get("id")}
        incoming_ids: set[str] = set()
        for raw in incoming_nodes:
            nid = str(raw.get("id") or "")
            if not nid:
                continue
            incoming_ids.add(nid)
            entry = copy.deepcopy(raw)
            owner = _module_of(entry)
            if owner in ("", module_id):
                _set_module(entry, module_id)
            if nid not in node_map:
                node_map[nid] = len(existing_nodes)
                existing_nodes.append(entry)
                summary["added"] += 1
                change("classification_node", nid, "add")
                continue
            idx = node_map[nid]
            current = existing_nodes[idx]
            cur_owner = _module_of(current)
            if cur_owner not in ("", module_id):
                conflict("classification_node", nid, cur_owner)
                if not adopt:
                    continue
                existing_nodes[idx] = entry
                summary["adopted"] += 1
                change("classification_node", nid, "adopt")
                continue
            if _canonical(entry) != _canonical(current):
                existing_nodes[idx] = entry
                summary["updated"] += 1
                change("classification_node", nid, "update")
            else:
                summary["unchanged"] += 1
        for idx, item in enumerate(existing_nodes):
            nid = str(item.get("id") or "")
            if not nid or nid in incoming_ids or _module_of(item) != module_id:
                continue
            if item.get("status") == "deprecated":
                continue
            item = copy.deepcopy(item)
            item["status"] = "deprecated"
            existing_nodes[idx] = item
            summary["deprecated"] += 1
            deprecated_items.append({"kind": "classification_node", "name": nid})
            change("classification_node", nid, "deprecated")
        result["nodes"] = existing_nodes
        for key in ("id", "name"):
            if key not in result and key in incoming_cls:
                result[key] = incoming_cls[key]
        return result

    classification = merge_classification(
        schema.get("classification"), incoming_schema.get("classification"),
    )
    if classification is not None:
        schema["classification"] = classification

    # 保留 metrics/tools 与其他顶层字段
    schema["metrics"] = copy.deepcopy(
        existing_schema.get("metrics")
        if existing_schema.get("metrics") is not None
        else incoming_schema.get("metrics") or []
    )
    for key in ("tools", "extensions", "disambiguation"):
        if key not in schema and key in incoming_schema:
            schema[key] = copy.deepcopy(incoming_schema[key])

    normalized = normalize_schema(schema)
    # normalize_schema 目前不负责保留这些可选的模块字段：确保它们在规范化后仍在
    for key in ("constraints", "prompt_hints", "axioms", "classification", "extensions"):
        if key in schema and key not in normalized:
            normalized[key] = copy.deepcopy(schema[key])

    return MergeResult(
        schema=normalized,
        summary=summary,
        changes=changes,
        deprecated=deprecated_items,
        conflicts=conflicts,
        warnings=warnings,
    )


__all__ = ["MergeResult", "merge_module"]
