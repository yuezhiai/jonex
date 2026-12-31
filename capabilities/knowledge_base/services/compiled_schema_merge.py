# -*- coding:utf-8 -*-
"""compiled TBox 的模块级合并（结构化支持关闭时的 OB 发布目标）。纯函数，无 IO。"""
from __future__ import annotations

import copy
import hashlib
import json

from .abstract_schema_merge import MergeResult


def _canonical(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _module_of(entry) -> str:
    if not isinstance(entry, dict):
        return ""
    return str(entry.get("module_id") or entry.get("module") or "").strip()


def _set_module(entry: dict, module_id: str) -> None:
    entry["module_id"] = module_id
    entry.pop("module", None)


def _union_strings(existing, incoming) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in [*(existing or []), *(incoming or [])]:
        value = str(item).strip()
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _merge_attributes(existing, incoming) -> list[dict]:
    result = copy.deepcopy([a for a in (existing or []) if isinstance(a, dict)])
    by_name = {str(a.get("name")): idx for idx, a in enumerate(result) if a.get("name")}
    for raw in incoming or []:
        if not isinstance(raw, dict) or not raw.get("name"):
            continue
        name = str(raw["name"])
        if name not in by_name:
            by_name[name] = len(result)
            result.append(copy.deepcopy(raw))
            continue
        idx = by_name[name]
        merged = copy.deepcopy(result[idx])
        for key, value in raw.items():
            merged[key] = copy.deepcopy(value)
        result[idx] = merged
    return result


def _merge_entity(existing: dict, incoming: dict, module_id: str) -> dict:
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key == "attributes":
            continue
        if key == "aliases":
            merged["aliases"] = _union_strings(existing.get("aliases"), value)
        else:
            merged[key] = copy.deepcopy(value)
    merged["attributes"] = _merge_attributes(existing.get("attributes"), incoming.get("attributes"))
    merged["aliases"] = merged.get("aliases") or []
    _set_module(merged, module_id)
    return merged


def _merge_relation(existing: dict, incoming: dict, module_id: str) -> dict:
    merged = copy.deepcopy(existing)
    for key, value in incoming.items():
        if key == "aliases":
            merged["aliases"] = _union_strings(existing.get("aliases"), value)
        elif key in ("source_types", "target_types"):
            merged[key] = _union_strings(existing.get(key), value)
        else:
            merged[key] = copy.deepcopy(value)
    _set_module(merged, module_id)
    return merged


def _constraint_key(item: dict) -> str:
    target_code = str(item.get("target_code") or "").strip()
    target_type = str(item.get("target_type") or "").strip().lower()
    ctype = str(item.get("constraint_type") or item.get("type") or "custom").strip()
    if target_code:
        return f"{ctype}|{target_type}|{target_code}"
    return str(item.get("id") or item.get("name") or "")


def merge_compiled_module(
    existing: dict,
    incoming: dict,
    *,
    module_id: str,
    adopt: bool = False,
) -> MergeResult:
    """把 incoming compiled 形状按模块合并进 existing。

    - 实体/关系按名称对齐，未出现且归属本模块（或存量无 module_id）的条目标记 deprecated；
    - 其他模块归属的条目冲突（adopt=True 才接管）；
    - 约束按 type|target_type|target_code 对齐，未出现且归属本模块的移除并计入 deprecated；
    - 现有条目的未知扩展字段（如 physical_name/coverage）在合并时保留。
    """
    module_id = str(module_id or "").strip()
    existing_schema = copy.deepcopy(existing or {})
    incoming_schema = copy.deepcopy(incoming or {})
    schema = {
        "entity_types": copy.deepcopy(existing_schema.get("entity_types") or []),
        "relation_types": copy.deepcopy(existing_schema.get("relation_types") or []),
        "constraints": copy.deepcopy(existing_schema.get("constraints") or []),
        "disambiguation": copy.deepcopy(
            incoming_schema.get("disambiguation")
            if isinstance(incoming_schema.get("disambiguation"), dict)
            else existing_schema.get("disambiguation")
            or {"case_insensitive": True, "alias_merge": True}
        ),
    }
    summary = {
        "added": 0, "updated": 0, "deprecated": 0,
        "unchanged": 0, "conflicts": 0, "adopted": 0,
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
            "kind": kind, "name": name,
            "existing_module": owner, "reason": "owned by another module",
        })
        change(kind, name, "conflict", owner)

    def merge_list(kind: str, key_field: str, merge_fn) -> list[dict]:
        result = schema[key_field]
        index = {
            str(item.get("name")): idx
            for idx, item in enumerate(result)
            if isinstance(item, dict) and item.get("name")
        }
        incoming_names: set[str] = set()
        for raw in incoming_schema.get(key_field) or []:
            if not isinstance(raw, dict) or not raw.get("name"):
                continue
            name = str(raw["name"])
            incoming_names.add(name)
            if name not in index:
                added = copy.deepcopy(raw)
                _set_module(added, module_id)
                index[name] = len(result)
                result.append(added)
                summary["added"] += 1
                change(kind, name, "add")
                continue
            idx = index[name]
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
            name = str(item.get("name") or "")
            if not name or name in incoming_names:
                continue
            owner = _module_of(item)
            if owner not in ("", module_id):
                continue
            if item.get("status") == "deprecated":
                continue
            updated = copy.deepcopy(item)
            updated["status"] = "deprecated"
            result[idx] = updated
            summary["deprecated"] += 1
            deprecated_items.append({"kind": kind, "name": name})
            change(kind, name, "deprecated")
        return result

    schema["entity_types"] = merge_list("entity", "entity_types", _merge_entity)
    schema["relation_types"] = merge_list("relation", "relation_types", _merge_relation)

    # constraints：按语义 key 合并，缺失的本模块约束直接移除并计入 deprecated
    existing_constraints = schema["constraints"]
    by_key = {
        _constraint_key(item): idx
        for idx, item in enumerate(existing_constraints)
        if isinstance(item, dict) and _constraint_key(item)
    }
    incoming_keys: set[str] = set()
    kept_constraints: list[dict] = []
    removed_idx: set[int] = set()
    for raw in incoming_schema.get("constraints") or []:
        if not isinstance(raw, dict):
            continue
        key = _constraint_key(raw)
        if not key:
            continue
        if key not in by_key:
            entry = copy.deepcopy(raw)
            _set_module(entry, module_id)
            by_key[key] = len(existing_constraints)
            existing_constraints.append(entry)
            incoming_keys.add(key)
            summary["added"] += 1
            change("constraint", key, "add")
            continue
        incoming_keys.add(key)
        idx = by_key[key]
        current = existing_constraints[idx]
        owner = _module_of(current)
        if owner not in ("", module_id):
            conflict("constraint", key, owner)
            if not adopt:
                continue
            entry = copy.deepcopy(raw)
            _set_module(entry, module_id)
            existing_constraints[idx] = entry
            summary["adopted"] += 1
            change("constraint", key, "adopt")
            continue
        merged = copy.deepcopy(current)
        for k, v in raw.items():
            merged[k] = copy.deepcopy(v)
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
        key = _constraint_key(item)
        if not key or key in incoming_keys:
            kept_constraints.append(item)
            continue
        owner = _module_of(item)
        if owner in ("", module_id):
            removed_idx.add(idx)
            summary["deprecated"] += 1
            deprecated_items.append({"kind": "constraint", "name": key})
            change("constraint", key, "deprecated")
            continue
        kept_constraints.append(item)
    schema["constraints"] = kept_constraints

    return MergeResult(
        schema=schema,
        summary=summary,
        changes=changes,
        deprecated=deprecated_items,
        conflicts=conflicts,
        warnings=warnings,
    )


def compiled_publish_fingerprint(schema) -> str:
    """compiled TBox 发布回读指纹（只覆盖声明内容，不含版本/时间戳）。"""
    payload = {
        "entity_types": (schema or {}).get("entity_types") or [],
        "relation_types": (schema or {}).get("relation_types") or [],
        "constraints": (schema or {}).get("constraints") or [],
        "disambiguation": (schema or {}).get("disambiguation") or {},
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str,
    )
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


__all__ = ["merge_compiled_module", "compiled_publish_fingerprint"]
