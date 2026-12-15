# -*- coding: utf-8 -*-
"""阶段一：NL2SQL 结果列的字段级单位/展示名（纯函数）。

来源是编译 schema 的属性 `description`（由 semantic 发布的列注释写入）：

```text
收入（万元） | unit=万元
```

模型生成的 SQL 常给列起别名（`c1 AS revenue`），所以按 **SQL 投影顺序**
把结果列映射回底层物理列，再查属性表；映射不到（`SELECT *`、聚合别名无
底层列等）时只回退成列名，不猜单位。
"""
from __future__ import annotations

from typing import Any

try:  # 与 guard 同口径：sqlglot 是既有依赖
    import sqlglot
    from sqlglot import exp
except ImportError:  # pragma: no cover
    sqlglot = None
    exp = None


def _attr_meta(attribute: dict) -> dict:
    description = str(attribute.get("description") or "").strip()
    display = description
    unit = ""
    if "|" in description:
        head, _, tail = description.partition("|")
        display = head.strip()
        for part in tail.split("|"):
            part = part.strip()
            if part.startswith("unit="):
                unit = part[len("unit="):].strip()
    name = str(attribute.get("name") or "").strip()
    physical = str(attribute.get("physical_name") or "").strip() or name
    return {
        "name": name,
        "physical_name": physical,
        "display_name": display or name or physical,
        "unit": unit,
        "precision": attribute.get("precision"),
        "dimension": attribute.get("dimension"),
    }


def attribute_map(
    entity_types: list | None, entity_name: str,
) -> dict[str, dict]:
    """实体属性 → {logical/physical 名: 元数据}。"""
    entity = None
    for item in entity_types or []:
        if isinstance(item, dict) and str(item.get("name") or "") == entity_name:
            entity = item
            break
    out: dict[str, dict] = {}
    for attribute in (entity or {}).get("attributes") or []:
        if not isinstance(attribute, dict):
            continue
        meta = _attr_meta(attribute)
        for key in (meta["name"], meta["physical_name"]):
            if key:
                out[key] = meta
    return out


def _projection_columns(sql: str, engine: str) -> list[str] | None:
    """SQL 投影 → 底层列名列表（与结果列同序）；无法解析返回 None。"""
    if not sqlglot:
        return None
    dialect = "postgres" if (engine or "").lower() in ("postgres", "postgresql") else None
    try:
        parsed = sqlglot.parse_one(sql, read=dialect)
    except Exception:  # noqa: BLE001 — 解析失败按无元数据处理
        return None
    select = parsed.find(exp.Select)
    if select is None:
        return None
    columns: list[str] = []
    for projection in select.expressions:
        if isinstance(projection, exp.Star):
            return None
        node = projection.this if isinstance(projection, exp.Alias) else projection
        if isinstance(node, exp.Paren):
            node = node.this
        if isinstance(node, exp.Cast):
            node = node.this
        # 只认**纯列**投影（可带 AS 别名）。聚合/子查询/算术表达式不映射内部列：
        # 否则 `SUM(c57)` 会被当成 c57、`COUNT(DISTINCT c0)` 会错配成别的列，
        # 展示名张冠李戴（96 真机：分公司合计被标成“公司两融余额”、数量被标成“日期”）。
        columns.append(str(node.name) if isinstance(node, exp.Column) else "")
    return columns


def build_column_meta(
    sql: str,
    columns: list[str],
    attributes: dict[str, dict],
    *,
    engine: str = "postgres",
) -> list[dict]:
    """结果列 → 字段元数据（name/display_name/unit）；映射不到不猜。"""
    projections = _projection_columns(sql, engine)
    meta: list[dict] = []
    for index, name in enumerate(columns or []):
        base = projections[index] if projections and index < len(projections) else ""
        attribute = attributes.get(base) or attributes.get(str(name))
        if attribute:
            item = {
                "name": str(name),
                "display_name": attribute["display_name"],
                "unit": attribute["unit"],
            }
            if attribute.get("precision") not in (None, ""):
                item["precision"] = attribute["precision"]
            if attribute.get("dimension") not in (None, ""):
                item["dimension"] = attribute["dimension"]
            meta.append(item)
        else:
            meta.append({
                "name": str(name),
                "display_name": str(name),
                "unit": "",
            })
    return meta


__all__ = ["attribute_map", "build_column_meta"]
