#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""结构化约束（4 类）的 SHACL 投影与运行态校验（纯函数，无 IO）。

- 只消费结构化约束：required_attribute / unique_attribute / value_range /
  relation_cardinality；自由文本 prompt_hint/expression 不进入校验；
- 运行态开关默认关闭：``SHACL_RUNTIME_VALIDATION_ENABLED``；
- severity 透传到违规项（error → Violation 语义，warning → Warning 语义）。
"""
from __future__ import annotations

import os
from collections import Counter, defaultdict
from typing import Any

STRUCTURED_CONSTRAINT_TYPES = frozenset({
    "required_attribute",
    "unique_attribute",
    "value_range",
    "relation_cardinality",
})


def runtime_validation_enabled() -> bool:
    raw = os.getenv("SHACL_RUNTIME_VALIDATION_ENABLED", "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _constraints(schema: dict) -> list[dict]:
    result: list[dict] = []
    for item in (schema or {}).get("constraints") or []:
        if not isinstance(item, dict):
            continue
        if item.get("constraint_type") not in STRUCTURED_CONSTRAINT_TYPES:
            continue
        if item.get("enabled") is False:
            result.append(item)
        else:
            result.append(item)
    return result


def _severity(item: dict) -> str:
    return item.get("severity") if item.get("severity") in ("error", "warning") else "warning"


def shacl_shapes_from_constraints(schema: dict) -> list[dict]:
    """compiled/abstract constraints → SHACL JSON-LD 风格 shapes。"""
    shapes: list[dict] = []
    for item in _constraints(schema):
        ctype = item.get("constraint_type")
        target_type = str(item.get("target_type") or "").strip().lower()
        target_code = str(item.get("target_code") or "").strip()
        if not target_code:
            continue
        cid = str(item.get("id") or item.get("name") or f"{ctype}:{target_code}")
        severity = "sh:Violation" if _severity(item) == "error" else "sh:Warning"
        base: dict[str, Any] = {
            "@id": f"urn:jonex:shacl:constraint:{cid}",
            "@type": "sh:NodeShape",
            "nx:constraintId": cid,
            "nx:constraintType": ctype,
            "sh:severity": severity,
        }
        if item.get("enabled") is False:
            base["sh:deactivated"] = True
        if item.get("description"):
            base["sh:message"] = item["description"]
        if ctype == "relation_cardinality":
            base.update({
                "sh:targetClass": f"urn:jonex:relation:{target_code}",
                "sh:path": f"urn:jonex:relation:{target_code}",
                "sh:minCount": int(item.get("min") if item.get("min") is not None else 0),
            })
            if item.get("max") != "unbounded":
                base["sh:maxCount"] = int(item.get("max") if item.get("max") is not None else 0)
            shapes.append(base)
            continue
        if target_type == "attribute" and "." in target_code:
            entity, attribute = target_code.split(".", 1)
            path = f"urn:jonex:attribute:{entity}.{attribute}"
            target_class = f"urn:jonex:entity:{entity}"
        elif target_type == "entity":
            path = f"urn:jonex:entity:{target_code}"
            target_class = f"urn:jonex:entity:{target_code}"
        else:
            continue
        base["sh:targetClass"] = target_class
        base["sh:path"] = path
        if ctype == "required_attribute":
            base["sh:minCount"] = 1
        elif ctype == "value_range":
            if item.get("min") is not None:
                base["sh:minInclusive"] = item["min"]
            if item.get("max") is not None:
                base["sh:maxInclusive"] = item["max"]
        elif ctype == "unique_attribute":
            base["nx:shaclTemplate"] = "urn:jonex:shacl:template:unique_attribute:v1"
            base["sh:sparql"] = {
                "@type": "sh:SPARQLConstraint",
                "sh:message": item.get("description") or f"Attribute {attribute} must be unique",
                "sh:select": (
                    "SELECT $this ?value WHERE {\n"
                    f"  $this <{path}> ?value .\n"
                    f"  ?other <{path}> ?value .\n"
                    '  FILTER(?other != $this && ?value != "")\n'
                    "}"
                ),
            }
        shapes.append(base)
    return shapes


def _violation(
    item: dict, *, entity: str, path: str, message: str, value: Any = None,
) -> dict:
    out = {
        "constraint_id": str(item.get("id") or item.get("name") or ""),
        "constraint_type": item.get("constraint_type"),
        "severity": _severity(item),
        "entity": entity,
        "path": path,
        "message": message,
    }
    if value is not None:
        out["value"] = value
    return out


def _compare_in_range(value: Any, min_v: Any, max_v: Any) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if min_v is not None:
            try:
                if value < float(min_v):
                    return False
            except (TypeError, ValueError):
                pass
        if max_v is not None:
            try:
                if value > float(max_v):
                    return False
            except (TypeError, ValueError):
                pass
        return True
    if isinstance(value, str):
        if min_v is not None and value < str(min_v):
            return False
        if max_v is not None and value > str(max_v):
            return False
    return True


def validate_entity_records(
    schema: dict, entity: str, records: list[dict], *, enabled: bool | None = None,
) -> list[dict]:
    if enabled is None:
        enabled = runtime_validation_enabled()
    if not enabled:
        return []

    violations: list[dict] = []
    entity_constraints = [
        item for item in _constraints(schema)
        if str(item.get("target_type") or "").strip().lower() == "attribute"
        and str(item.get("target_code") or "").startswith(f"{entity}.")
    ]
    for item in entity_constraints:
        if item.get("enabled") is False:
            continue
        attribute = str(item.get("target_code")).split(".", 1)[1]
        ctype = item.get("constraint_type")
        path = f"{entity}.{attribute}"
        if ctype == "required_attribute":
            for index, record in enumerate(records):
                if not isinstance(record, dict):
                    continue
                if record.get(attribute) in (None, ""):
                    violations.append(_violation(
                        item, entity=entity, path=path,
                        message=f"{path} is required",
                        value=record.get(attribute),
                    ))
        elif ctype == "value_range":
            min_v, max_v = item.get("min"), item.get("max")
            for record in records:
                if not isinstance(record, dict):
                    continue
                value = record.get(attribute)
                if value is None:
                    continue
                if not _compare_in_range(value, min_v, max_v):
                    violations.append(_violation(
                        item, entity=entity, path=path,
                        message=f"{path} value {value!r} out of range [{min_v}, {max_v}]",
                        value=value,
                    ))
        elif ctype == "unique_attribute":
            buckets: dict[Any, list[int]] = defaultdict(list)
            for index, record in enumerate(records):
                if not isinstance(record, dict):
                    continue
                value = record.get(attribute)
                if value in (None, ""):
                    continue
                buckets[value].append(index)
            for value, rows in buckets.items():
                if len(rows) > 1:
                    violations.append(_violation(
                        item, entity=entity, path=path,
                        message=f"{path} value {value!r} is duplicated ({len(rows)} rows)",
                        value=value,
                    ))
    return violations


def validate_dataset(
    schema: dict, dataset: dict, *, enabled: bool | None = None,
) -> list[dict]:
    """校验数据集：``{entities: {实体名: [记录]}, relations: {关系名: [{source,target}]}}``。"""
    if enabled is None:
        enabled = runtime_validation_enabled()
    if not enabled:
        return []
    entities_data = (dataset or {}).get("entities") or {}
    relations_data = (dataset or {}).get("relations") or {}
    violations: list[dict] = []

    for entity, records in entities_data.items():
        if isinstance(records, list):
            violations.extend(validate_entity_records(
                schema, entity, records, enabled=True,
            ))

    relation_defs = {
        str(r.get("name")): r for r in (schema or {}).get("relation_types") or []
        if isinstance(r, dict) and r.get("name")
    }
    for item in _constraints(schema):
        if item.get("enabled") is False:
            continue
        if item.get("constraint_type") != "relation_cardinality":
            continue
        if str(item.get("target_type") or "").strip().lower() != "relation":
            continue
        relation_name = str(item.get("target_code") or "")
        relation = relation_defs.get(relation_name) or {}
        source_entity = str(relation.get("source") or "")
        instances = relations_data.get(relation_name) or []
        counts: Counter = Counter()
        for inst in instances:
            if isinstance(inst, dict):
                source = inst.get("source")
            elif isinstance(inst, (tuple, list)) and len(inst) >= 1:
                source = inst[0]
            else:
                continue
            if source is not None:
                counts[str(source)] += 1
        source_ids = [
            str(record.get("id"))
            for record in (entities_data.get(source_entity) or [])
            if isinstance(record, dict) and record.get("id") is not None
        ]
        min_v = int(item.get("min") if item.get("min") is not None else 0)
        max_raw = item.get("max")
        max_v = None if max_raw == "unbounded" else int(max_raw if max_raw is not None else 0)
        for source_id in sorted(set(source_ids) | set(counts)):
            count = counts.get(source_id, 0)
            if count < min_v or (max_v is not None and count > max_v):
                violations.append({
                    **_violation(
                        item,
                        entity=source_entity or "?",
                        path=relation_name,
                        message=(
                            f"{relation_name} cardinality for source {source_id}: "
                            f"{count} not in [{min_v}, "
                            f"{'unbounded' if max_v is None else max_v}]"
                        ),
                    ),
                    "count": count,
                })
    return violations


__all__ = [
    "STRUCTURED_CONSTRAINT_TYPES",
    "runtime_validation_enabled",
    "shacl_shapes_from_constraints",
    "validate_dataset",
    "validate_entity_records",
]
