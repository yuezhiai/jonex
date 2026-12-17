"""事实派生：把「可推算」的事实算出来，并标明来源。

真标签核对暴露的一类缺失不是漏抽，而是文件没有直接写出可计算的对象属性：

- `expiry_date`：包装通常只写「保质期 12 个月」，不写到期日
- `max_surface_area_cm2`：只有宽高（mm），面积要自己算

派生必须可追溯：每条派生事实在证据里记 `derived_from`（用了哪几条事实），
置信度低于直接读到的值 —— 否则以后追责分不清「读到的」和「算出来的」。
"""

from __future__ import annotations

import calendar
import re
from datetime import date, datetime
from typing import Optional

from .fact_catalog import FactCatalog
from .ruleset_eval import FactObservation

DERIVED_CONFIDENCE = 0.7

_MONTHS_RE = re.compile(r"(\d{1,3})\s*(个月|月|年)")


def parse_shelf_life_months(value: object) -> Optional[int]:
    """「12 个月」「1.5 年」这类写法 → 月数；认不出返回 None（不猜）。"""
    text = str(value or "")
    match = _MONTHS_RE.search(text)
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2)
    return amount * 12 if unit == "年" else amount


def add_months(day: date, months: int) -> date:
    month_index = day.month - 1 + months
    year = day.year + month_index // 12
    month = month_index % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _as_date(value: object) -> Optional[date]:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d", "%Y年%m月%d日"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _as_float(value: object) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def derive(
    observations: dict[str, FactObservation],
    catalog: FactCatalog,
) -> tuple[dict[str, FactObservation], list[dict]]:
    """按目录里存在的派生事实补齐观测。已有值不覆盖；输入不全则跳过。"""
    allowed = {entry.path for entry in catalog.entries}
    derived: list[dict] = []
    result = dict(observations)

    def put(path: str, value: object, sources: list[str], note: str) -> None:
        entry = catalog.get(path)
        if path in result or entry is None:
            return
        if entry.value_type == "number":
            coerced = _as_float(value)
        elif entry.value_type == "date":
            day = _as_date(value)
            coerced = day.isoformat() if day else None
        else:
            coerced = value
        if coerced is None:
            return
        result[path] = FactObservation(path=path, value=coerced, confidence=DERIVED_CONFIDENCE, qualified=True)
        derived.append({
            "path": path,
            "value": coerced,
            "derived_from": sources,
            "note": note,
        })

    # Derived review facts are defined by ontology attribute names, not fixed
    # domain-package paths. Every entity declaring the attributes gets the same
    # deterministic derivation.
    attributes_by_entity: dict[str, dict[str, str]] = {}
    for entry in catalog.entries:
        if entry.ontology_kind != "attribute" or not entry.entity or not entry.attribute:
            continue
        attributes_by_entity.setdefault(entry.entity, {})[entry.attribute] = entry.path

    for attributes in attributes_by_entity.values():
        expiry_path = attributes.get("expiry_date")
        production_path = attributes.get("production_date")
        shelf_path = attributes.get("shelf_life")
        if expiry_path and production_path and shelf_path and expiry_path not in result:
            production = result.get(production_path)
            shelf = result.get(shelf_path)
            if production is not None and shelf is not None:
                day = _as_date(production.value)
                months = parse_shelf_life_months(shelf.value)
                if day is not None and months:
                    put(expiry_path, add_months(day, months), [production_path, shelf_path],
                        "production_date + shelf_life")
        if production_path and expiry_path and shelf_path and production_path not in result:
            expiry = result.get(expiry_path)
            shelf = result.get(shelf_path)
            if expiry is not None and shelf is not None:
                day = _as_date(expiry.value)
                months = parse_shelf_life_months(shelf.value)
                if day is not None and months:
                    put(production_path, add_months(day, -months), [expiry_path, shelf_path],
                        "expiry_date - shelf_life")
        area_path = attributes.get("max_surface_area_cm2")
        width_path = attributes.get("width_mm")
        height_path = attributes.get("height_mm")
        if area_path and width_path and height_path and area_path not in result:
            width = result.get(width_path)
            height = result.get(height_path)
            if width is not None and height is not None:
                width_mm = _as_float(width.value)
                height_mm = _as_float(height.value)
                if width_mm and height_mm:
                    put(area_path, round(width_mm * height_mm / 100.0, 2), [width_path, height_path],
                        "width_mm * height_mm / 100")
    return result, derived
