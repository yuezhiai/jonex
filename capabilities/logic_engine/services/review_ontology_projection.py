"""规则审查的合格事实 → 本体实例（编译资产）投影载荷。

纯映射，不落库：落库走 knowledge_base 的 project_logic_review_instances
（写 Neo4j OntologyEntity + embedding）。

映射口径：
- 只看 fact catalog 里 ontology_kind ∈ (entity, attribute) 的观测（entity.<Entity>[.<attr>]）；
- 只收 qualified 的观测（reader 判合格；缺省按合格）；
- 每份文档按实体类型聚合成**一个实例**：name 取主属性（见 NAME_PREFERENCE），
  其余属性进 attributes；confidence 取该实体有效观测的最小值；
- 没有任何属性值的实体（只有 entity.<Entity> 存在性事实）跳过：没有名字可当实例名。
"""
from __future__ import annotations

from typing import Any

# 实例名优先取这些属性（本体 schema 里一般没有 is_primary_key 标，按常见命名兜底）
NAME_PREFERENCE = ("name", "legal_name", "full_name", "title", "model", "address", "definition", "date")


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(part for part in (_as_text(item) for item in value) if part)
    if isinstance(value, dict):
        return "; ".join(
            f"{key}: {text}"
            for key, text in ((k, _as_text(v)) for k, v in value.items())
            if text
        )
    return str(value).strip()


def build_review_instances(catalog, observations: dict, *, file_name: str = "") -> list[dict]:
    grouped: dict[str, dict] = {}
    for path, observation in (observations or {}).items():
        entry = catalog.get(path) if catalog is not None else None
        if entry is None:
            continue
        if str(entry.ontology_kind or "") not in ("attribute", "entity"):
            continue
        if not bool(getattr(observation, "qualified", True)):
            continue
        entity = str(entry.entity or "").strip()
        if not entity:
            continue
        value = _as_text(getattr(observation, "value", None))
        attribute = str(entry.attribute or "").strip()
        group = grouped.setdefault(entity, {"attributes": {}, "confidences": []})
        try:
            group["confidences"].append(float(getattr(observation, "confidence", 1.0)))
        except (TypeError, ValueError):
            group["confidences"].append(0.0)
        if attribute and value:
            group["attributes"][attribute] = value
        # 只有 entity.<Entity> 存在性事实（无 attribute）：只参与置信度，不产生属性

    instances: list[dict] = []
    for entity_type in sorted(grouped):
        group = grouped[entity_type]
        attributes: dict[str, str] = group["attributes"]
        if not attributes:
            continue
        name = ""
        for key in NAME_PREFERENCE:
            if attributes.get(key):
                name = attributes[key]
                break
        if not name:
            name = next(iter(attributes.values()))
        confidences = group["confidences"]
        instances.append({
            "entity_type": entity_type,
            "name": name[:200],
            "attributes": attributes,
            "aliases": [],
            "description": f"规则审查投影 · {file_name}" if file_name else "规则审查投影",
            "confidence": min(confidences) if confidences else 0.0,
        })
    return instances
