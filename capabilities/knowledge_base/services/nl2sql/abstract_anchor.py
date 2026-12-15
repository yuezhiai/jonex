# -*- coding: utf-8 -*-
"""抽象 Schema → 语义锚点投影（仅用于 NL→SQL 规划，不做事实源）。

设计边界：
- 只读 active 抽象 Schema；
- 实体落点 / 属性落点 / 关系落点都必须在**已验证编译 Schema**里精确命中，
  命中失败只跳过该条（记 stale_reason），不按名称猜测、不回退生成 SQL；
- 跨数据源关系只记为线索，不生成 join；
- 锚点只做候选排序增强，不删除物理表候选；guard/权限仍只认物理表/列。
"""
from __future__ import annotations

import re
from typing import Iterable


_MATCH_STOP = {
    "记录", "数据", "明细", "信息", "一行", "日度", "序列", "统计", "表",
}


def _grams(text: str) -> set[str]:
    """中文二元组 + 英文/数字词（与 data_search._cjk_grams 同口径）。"""
    folded = str(text or "").casefold()
    out: set[str] = set()
    for token in re.findall(r"[a-z0-9_]+", folded):
        if len(token) >= 2:
            out.add(token)
    for chunk in re.findall(r"[一-鿿]+", folded):
        for index in range(len(chunk) - 1):
            out.add(chunk[index:index + 2])
    return out


def _abstract_entity_text(entity: dict) -> str:
    """实体主题文本：name / display_name / description / aliases。

    **不包含属性描述**：属性里的“进站/出站”等词会让测试表也命中“工序过站”
    类问题（Q7/Q8 曾在测试表与过站表之间打平）。属性仅用于列落点映射。
    """
    parts = [
        str(entity.get("name") or ""),
        str(entity.get("display_name") or ""),
        str(entity.get("description") or ""),
    ]
    parts.extend(str(a) for a in (entity.get("aliases") or []))
    return " ".join(p for p in parts if p)


def _abstract_entity_attr_text(entity: dict) -> str:
    """实体属性文本（display_name + description）：只用于跨表主表的弱排序。"""
    parts: list[str] = []
    for attr in entity.get("attributes") or []:
        if not isinstance(attr, dict):
            continue
        parts.append(str(attr.get("display_name") or ""))
        parts.append(str(attr.get("description") or ""))
    return " ".join(part for part in parts if part)


def _entity_position(question: str, entity: dict) -> int:
    """问题中实体别名/显示名最早出现的位置（没有命中返回大数）。"""
    text = str(question or "")
    positions: list[int] = []
    candidates = [str(entity.get("display_name") or "")]
    candidates.extend(str(a) for a in (entity.get("aliases") or []))
    for alias in candidates:
        alias = alias.strip()
        if len(alias) < 2:
            continue
        pos = text.find(alias)
        if pos >= 0:
            positions.append(pos)
    return min(positions) if positions else 10 ** 9


def build_anchors(
    schema: dict,
    bundles: dict[str, dict],
    *,
    question: str = "",
) -> list[dict]:
    """active 抽象 Schema × 已验证编译 Schema → `SemanticAnchor` 列表。

    `bundles`：`{data_source_id: {"entities": {entity_name: compiled_entity}}}`。
    """
    grams = _grams(question) if question else set()
    anchors: list[dict] = []
    for entity in (schema or {}).get("entities") or []:
        if not isinstance(entity, dict) or not entity.get("name"):
            continue
        entity_name = str(entity.get("name"))
        score = (
            len((grams & _grams(_abstract_entity_text(entity))) - _MATCH_STOP)
            if grams else 0
        )
        attr_score = (
            len((grams & _grams(_abstract_entity_attr_text(entity))) - _MATCH_STOP)
            if grams else 0
        )
        position = _entity_position(question, entity)
        for source in entity.get("sources") or []:
            if not isinstance(source, dict):
                continue
            if source.get("included") is False:
                continue
            ds = str(source.get("data_source_id") or "")
            compiled_name = str(source.get("entity_name") or "")
            compiled = (
                (bundles.get(ds, {}).get("entities") or {}).get(compiled_name)
            )
            if not isinstance(compiled, dict):
                anchors.append({
                    "abstract_entity_id": entity_name,
                    "data_source_id": ds,
                    "compiled_entity_name": compiled_name,
                    "source_object_id": "",
                    "mapped_physical_columns": [],
                    "verified_join_edges": [],
                    "mapping_status": "skipped",
                    "stale_reason": "entity_gone",
                    "boost": 0,
                    "raw_boost": 0,
                    "attribute_boost": 0,
                    "match_position": position,
                })
                continue
            compiled_columns = {
                str(attr.get("name") or "")
                for attr in compiled.get("attributes") or []
                if isinstance(attr, dict) and attr.get("name")
            }
            mapped: list[dict] = []
            stale_reasons: list[str] = []
            for attr in entity.get("attributes") or []:
                if not isinstance(attr, dict):
                    continue
                for attr_source in attr.get("sources") or []:
                    if not isinstance(attr_source, dict):
                        continue
                    if attr_source.get("enabled") is False:
                        continue
                    if str(attr_source.get("data_source_id") or "") != ds:
                        continue
                    if str(attr_source.get("entity_name") or "") != compiled_name:
                        continue
                    col = str(attr_source.get("attribute_name") or "")
                    if col and col in compiled_columns:
                        mapped.append({
                            "abstract_attribute": str(attr.get("name") or ""),
                            "physical_name": col,
                            "description": str(attr.get("description") or ""),
                        })
                    elif col:
                        stale_reasons.append(f"attribute_gone:{col}")
            status = "resolved" if mapped else "partial"
            if not mapped and stale_reasons:
                status = "skipped"
            anchors.append({
                "abstract_entity_id": entity_name,
                "data_source_id": ds,
                "compiled_entity_name": compiled_name,
                "source_object_id": str(
                    compiled.get("source_object_id") or ""),
                "mapped_physical_columns": mapped,
                "verified_join_edges": [],
                "mapping_status": status,
                "stale_reason": ";".join(stale_reasons[:5]),
                "boost": min(score, 3) if mapped else 0,
                "raw_boost": score if mapped else 0,
                "attribute_boost": min(attr_score, 3) if mapped else 0,
                "match_position": position,
            })
    return anchors


def verified_join_edges(schema: dict, bundles: dict[str, dict]) -> list[dict]:
    """抽象关系 backings → 可验证的同源等值 join 边。

    只收：同一 data_source_id、两端实体都解析到编译实体、两端列都真实存在。
    `relation_name` 不要求对应编译关系（皇虎编译行无关系边）；无法验证一律跳过。
    """
    entity_sources: dict[str, list[tuple[str, str]]] = {}
    for entity in (schema or {}).get("entities") or []:
        if not isinstance(entity, dict) or not entity.get("name"):
            continue
        pairs: list[tuple[str, str]] = []
        for source in entity.get("sources") or []:
            if not isinstance(source, dict) or source.get("included") is False:
                continue
            ds = str(source.get("data_source_id") or "")
            name = str(source.get("entity_name") or "")
            if ds and name:
                pairs.append((ds, name))
        entity_sources[str(entity["name"])] = pairs

    def _columns(ds: str, name: str) -> set[str]:
        compiled = (bundles.get(ds, {}).get("entities") or {}).get(name)
        if not isinstance(compiled, dict):
            return set()
        return {
            str(attr.get("name") or "")
            for attr in compiled.get("attributes") or []
            if isinstance(attr, dict) and attr.get("name")
        }

    edges: list[dict] = []
    for relation in (schema or {}).get("relations") or []:
        if not isinstance(relation, dict):
            continue
        source_name = str(relation.get("source") or "")
        target_name = str(relation.get("target") or "")
        for backing in relation.get("backings") or []:
            if not isinstance(backing, dict):
                continue
            ds = str(backing.get("data_source_id") or "")
            from_column = str(backing.get("source_column") or "")
            to_column = str(backing.get("target_column") or "")
            if not ds or not from_column or not to_column:
                continue
            source_pair = next(
                (pair for pair in entity_sources.get(source_name, [])
                 if pair[0] == ds), None)
            target_pair = next(
                (pair for pair in entity_sources.get(target_name, [])
                 if pair[0] == ds), None)
            if not source_pair or not target_pair:
                continue
            from_table, to_table = source_pair[1], target_pair[1]
            if (from_column not in _columns(ds, from_table)
                    or to_column not in _columns(ds, to_table)):
                continue
            edges.append({
                "data_source_id": ds,
                "relation": str(relation.get("name") or ""),
                "from_table": from_table,
                "from_column": from_column,
                "to_table": to_table,
                "to_column": to_column,
                "origin": str(backing.get("origin") or "abstract"),
            })
    return edges


def anchor_boosts(
    schema: dict,
    bundles: dict[str, dict],
    *,
    question: str,
    data_source_id: str,
) -> dict[str, int]:
    """本数据源内「业务实体命中 → 编译实体」的有限加分（只做排序增强）。"""
    boosts: dict[str, int] = {}
    for anchor in build_anchors(schema, bundles, question=question):
        if anchor["data_source_id"] != data_source_id:
            continue
        if anchor["mapping_status"] != "resolved":
            continue
        name = anchor["compiled_entity_name"]
        if not name or not anchor["boost"]:
            continue
        boosts[name] = max(boosts.get(name, 0), int(anchor["boost"]))
    return boosts


def anchor_raw_boosts(
    schema: dict,
    bundles: dict[str, dict],
    *,
    question: str,
    data_source_id: str,
) -> dict[str, int]:
    """未封顶的交集分数（打平 tie-break 用；不参与 pin 的有限加分）。"""
    out: dict[str, int] = {}
    for anchor in build_anchors(schema, bundles, question=question):
        if anchor["data_source_id"] != data_source_id:
            continue
        if anchor["mapping_status"] != "resolved":
            continue
        name = anchor["compiled_entity_name"]
        if not name:
            continue
        out[name] = max(out.get(name, 0), int(anchor.get("raw_boost") or 0))
    return out


def anchor_positions(
    schema: dict,
    bundles: dict[str, dict],
    *,
    question: str,
    data_source_id: str,
) -> dict[str, int]:
    """命中的编译实体在问题里首次出现的位置（打平时的 tie-break）。"""
    out: dict[str, int] = {}
    for anchor in build_anchors(schema, bundles, question=question):
        if anchor["data_source_id"] != data_source_id:
            continue
        if anchor["mapping_status"] != "resolved":
            continue
        name = anchor["compiled_entity_name"]
        if not name:
            continue
        raw_position = anchor.get("match_position")
        position = (int(raw_position) if raw_position is not None
                    else 10 ** 9)
        out[name] = min(out.get(name, 10 ** 9), position)
    return out


def anchor_attribute_boosts(
    schema: dict,
    bundles: dict[str, dict],
    *,
    question: str,
    data_source_id: str,
) -> dict[str, int]:
    """属性 display_name/description 命中的弱加分（只用于跨表主表选表）。"""
    out: dict[str, int] = {}
    for anchor in build_anchors(schema, bundles, question=question):
        if anchor["data_source_id"] != data_source_id:
            continue
        if anchor["mapping_status"] != "resolved":
            continue
        name = anchor["compiled_entity_name"]
        if not name:
            continue
        out[name] = max(out.get(name, 0), int(anchor.get("attribute_boost") or 0))
    return out
