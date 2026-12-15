#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""编译 Schema「保留人工调整」的重新生成合并规则（纯函数，不连库）。

场景：数据源结构变化后从 catalog 重新生成，但人已在编辑 Schema 里改过实体名、
描述、属性、关系。默认合并策略：

- 物理表还在 → 保留人工实体；物理表没了 → 移除该实体；
- 物理列还在 → 保留人工属性（名称/描述优先），类型按最新 catalog 更新；
  物理列没了 → 移除该属性；
- 无法证明物理列已消失的属性（旧数据没有 `physical_name`）→ 保守保留；
- 人工关系端点仍存在 → 保留；端点实体被移除 → 移除该关系；
- 新表 / 新列 / 新关系 → 追加。

只有调用方显式选择「覆盖人工修改」时才跳过本模块、整份覆盖。
"""
from __future__ import annotations

from typing import Any


def _cf(value: Any) -> str:
    return str(value or "").strip().casefold()


def _entity_physical_key(entity: dict) -> str:
    return _cf(entity.get("source_object_id"))


def _attribute_key(attribute: dict) -> str:
    return _cf(attribute.get("physical_name")) or _cf(attribute.get("name"))


def _relation_key(relation: dict) -> tuple:
    source_relation_id = _cf(relation.get("source_relation_id"))
    if source_relation_id:
        return ("id", source_relation_id)
    return (
        "triple",
        _cf(relation.get("source")),
        _cf(relation.get("target")),
        _cf(relation.get("name")),
    )


def _merge_attributes(
    existing: dict, generated: dict,
) -> tuple[list[dict], int, int, int]:
    """返回 (合并属性, 保留数, 新增数, 移除数)。"""
    existing_attrs = [
        item for item in (existing.get("attributes") or [])
        if isinstance(item, dict)
    ]
    generated_attrs = [
        item for item in (generated.get("attributes") or [])
        if isinstance(item, dict)
    ]
    generated_by_key = {
        _attribute_key(item): item
        for item in generated_attrs
        if _attribute_key(item)
    }
    existing_keys = {
        _attribute_key(item) for item in existing_attrs if _attribute_key(item)
    }

    out: list[dict] = []
    kept = added = removed = 0
    for attribute in existing_attrs:
        key = _attribute_key(attribute)
        generated_attr = generated_by_key.get(key) if key else None
        if generated_attr is not None:
            merged = {**generated_attr, **attribute}
            # 物理事实以最新 catalog 为准，人工语义字段保留。
            merged["type"] = generated_attr.get("type") or attribute.get("type")
            merged["required"] = bool(
                generated_attr.get("required", attribute.get("required", False))
            )
            merged["is_primary_key"] = bool(
                generated_attr.get(
                    "is_primary_key", attribute.get("is_primary_key", False))
            )
            merged["physical_name"] = (
                attribute.get("physical_name")
                or generated_attr.get("physical_name")
                or attribute.get("name")
            )
            merged["description"] = (
                attribute.get("description")
                or generated_attr.get("description")
                or ""
            )
            merged["display_name"] = (
                attribute.get("display_name")
                or generated_attr.get("display_name")
                or attribute.get("name")
            )
            out.append(merged)
            kept += 1
        elif key and attribute.get("physical_name"):
            # 有明确物理列名、且新 catalog 里没有 → 字段确实没了。
            removed += 1
        else:
            # 没有 physical_name：无法证明字段消失，保守保留人工属性。
            out.append(attribute)
            kept += 1

    out_keys = {_attribute_key(item) for item in out if _attribute_key(item)}
    for generated_attr in generated_attrs:
        key = _attribute_key(generated_attr)
        if key and (key in existing_keys or key in out_keys):
            continue
        out.append(generated_attr)
        if key:
            out_keys.add(key)
        added += 1
    return out, kept, added, removed


def _merge_entity(existing: dict, generated: dict) -> dict:
    """人工字段优先、物理事实取最新；属性走逐列合并。"""
    attributes, _, _, _ = _merge_attributes(existing, generated)
    aliases: list[str] = []
    for source in (existing.get("aliases") or [], generated.get("aliases") or []):
        for alias in source:
            text = str(alias or "").strip()
            if text and text not in aliases:
                aliases.append(text)
    merged = {**generated, **existing}
    merged["name"] = existing.get("name") or generated.get("name")
    merged["description"] = (
        existing.get("description") or generated.get("description") or ""
    )
    merged["display_name"] = (
        existing.get("display_name")
        or generated.get("display_name")
        or merged["name"]
    )
    merged["aliases"] = aliases
    merged["source_object_id"] = (
        existing.get("source_object_id") or generated.get("source_object_id")
    )
    merged["attributes"] = attributes
    return merged


def merge_compiled_schema(
    current: dict | None,
    generated_entities: list[dict] | None,
    generated_relations: list[dict] | None,
) -> tuple[list[dict], list[dict], dict]:
    """把新生成的编译 Schema 与现有（含人工修改）合并，返回 (实体, 关系, 统计)。"""
    current = current if isinstance(current, dict) else {}
    existing_entities = [
        item for item in (current.get("entity_types") or [])
        if isinstance(item, dict)
    ]
    existing_relations = [
        item for item in (current.get("relation_types") or [])
        if isinstance(item, dict)
    ]
    generated_entities = [
        item for item in (generated_entities or [])
        if isinstance(item, dict)
    ]
    generated_relations = [
        item for item in (generated_relations or [])
        if isinstance(item, dict)
    ]

    generated_by_physical = {
        _entity_physical_key(item): item
        for item in generated_entities
        if _entity_physical_key(item)
    }
    generated_by_name = {
        _cf(item.get("name")): item
        for item in generated_entities
        if _cf(item.get("name"))
    }

    merged_entities: list[dict] = []
    used_generated: set[int] = set()
    name_map: dict[str, str] = {}
    existing_names: set[str] = set()
    entities_kept = entities_added = entities_removed = 0
    attributes_kept = attributes_added = attributes_removed = 0

    for entity in existing_entities:
        physical = _entity_physical_key(entity)
        generated = generated_by_physical.get(physical) if physical else None
        if physical and generated is None:
            # 物理表已不存在 → 移除该实体及其关系（关系在下面按端点清扫）。
            entities_removed += 1
            continue
        if generated is None:
            # 人工新建实体（无 source_object_id）或按名字能对上的表。
            generated = generated_by_name.get(_cf(entity.get("name")))
        if generated is not None:
            used_generated.add(id(generated))
            name_map[_cf(generated.get("name"))] = str(entity.get("name") or "")
            _, kept, added, removed = _merge_attributes(entity, generated)
            attributes_kept += kept
            attributes_added += added
            attributes_removed += removed
            entity = _merge_entity(entity, generated)
        merged_entities.append(entity)
        existing_names.add(_cf(entity.get("name")))
        entities_kept += 1

    for generated in generated_entities:
        if id(generated) in used_generated:
            continue
        name = str(generated.get("name") or "").strip()
        if not name or _cf(name) in existing_names:
            continue
        merged_entities.append(generated)
        existing_names.add(_cf(name))
        name_map[_cf(name)] = name
        entities_added += 1
        attributes_added += sum(
            1 for item in (generated.get("attributes") or [])
            if isinstance(item, dict)
        )

    surviving = {_cf(item.get("name")) for item in merged_entities}
    merged_relations: list[dict] = []
    existing_relation_keys: set[tuple] = set()
    relations_kept = relations_added = relations_removed = 0

    for relation in existing_relations:
        source = _cf(relation.get("source"))
        target = _cf(relation.get("target"))
        if source not in surviving or target not in surviving:
            relations_removed += 1
            continue
        merged_relations.append(relation)
        existing_relation_keys.add(_relation_key(relation))
        relations_kept += 1

    for relation in generated_relations:
        source = name_map.get(_cf(relation.get("source")), relation.get("source"))
        target = name_map.get(_cf(relation.get("target")), relation.get("target"))
        if _cf(source) not in surviving or _cf(target) not in surviving:
            continue
        mapped = {**relation, "source": source, "target": target}
        key = _relation_key(mapped)
        if key in existing_relation_keys:
            continue
        merged_relations.append(mapped)
        existing_relation_keys.add(key)
        relations_added += 1

    stats = {
        "entities_kept": entities_kept,
        "entities_added": entities_added,
        "entities_removed": entities_removed,
        "attributes_kept": attributes_kept,
        "attributes_added": attributes_added,
        "attributes_removed": attributes_removed,
        "relations_kept": relations_kept,
        "relations_added": relations_added,
        "relations_removed": relations_removed,
    }
    return merged_entities, merged_relations, stats


__all__ = ["merge_compiled_schema"]
