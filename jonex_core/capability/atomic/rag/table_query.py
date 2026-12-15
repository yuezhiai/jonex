# -*- coding: utf-8 -*-
"""[jonex] 阶段 0B：可信小表的受限查询计划与确定性执行。

边界（方案 §4.3）：

- **只接受 ``verified`` 的 TableDocument**（行列完整、表头可恢复、单位明确）；
- 计划是一份**封闭结构**：action / filters / aggregate / order_by / limit，
  不接受任意 SQL、表达式或列计算；
- 执行是全内存、确定性的：筛选、聚合、排序、Top N、按时间粒度的简单趋势；
- 失败返回稳定 ``reason_code``，**绝不回退到模型自由计算**。

数值口径：

- 单元格先按 ``Decimal`` 解析（去千分位/空白/百分号；会计负数 ``(1,200)`` → -1200）；
- 比较与聚合使用 ``Decimal``，避免浮点误差；
- 百分比 ``12.5%`` 解析为 ``12.5``（保持「列头声明的展示单位」口径）；
- 单位只从列头识别（如 ``收入（万元）``），不做跨单位换算。
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from .table_reader import (
    FIDELITY_VERIFIED,
    TableDocument,
    extract_units,
)

TABLE_NOT_ANSWERABLE = "table_not_answerable"
INVALID_PLAN = "invalid_plan"
UNSUPPORTED_OPERATION = "unsupported_operation"

ACTIONS = ("lookup", "filter", "top_n", "aggregate", "trend")
AGGREGATES = ("count", "sum", "avg", "min", "max")
OPERATORS = ("=", "!=", ">", ">=", "<", "<=", "contains")
DATE_GRAINS = ("day", "month", "quarter", "year")

MAX_ROWS = 100
MAX_GROUPS = 100
DEFAULT_ROWS_LIMIT = 20

_NUMBER_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?%?$")
_PAREN_NEGATIVE_RE = re.compile(r"^\((.+)\)$")
_DATE_PATTERNS = (
    re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$"),
    re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})$"),
    re.compile(r"^(\d{4})-(\d{1,2})$"),
    re.compile(r"^(\d{4})/(\d{1,2})$"),
    re.compile(r"^(\d{4})年(\d{1,2})月$"),
    re.compile(r"^(\d{4})(\d{2})$"),
)


def _fail(reason_code: str, reason: str, **extra: Any) -> dict:
    return {
        "ok": False,
        "reason_code": reason_code,
        "reason": reason,
        **extra,
    }


def parse_decimal(value: Any) -> Optional[Decimal]:
    """单元格 → Decimal；不是数值返回 None（不猜）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    text = str(value or "").strip().replace(" ", "").replace(" ", "")
    if not text:
        return None
    negative = False
    wrapped = _PAREN_NEGATIVE_RE.match(text)
    if wrapped:
        negative = True
        text = wrapped.group(1)
    if not _NUMBER_RE.match(text):
        return None
    text = text.replace(",", "").rstrip("%")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return -number if negative else number


def _looks_numeric(value: Any) -> bool:
    return parse_decimal(value) is not None


def _column_unit(header: str) -> str:
    units = extract_units([header])
    return units[0] if units else ""


def _column_type(document: TableDocument, index: int) -> str:
    values = [
        row[index] for row in document.rows
        if index < len(row) and str(row[index]).strip()
    ]
    if values and sum(1 for v in values if _looks_numeric(v)) >= max(2, len(values) // 2):
        return "number"
    return "string"


def _column_meta(document: TableDocument) -> list[dict]:
    out: list[dict] = []
    for index, header in enumerate(document.headers):
        out.append({
            "name": f"col_{index}",
            "display_name": str(header or f"col_{index}"),
            "unit": _column_unit(str(header or "")),
            "data_type": _column_type(document, index),
        })
    return out


def _parse_date(value: Any) -> Optional[date]:
    text = str(value or "").strip()
    for pattern in _DATE_PATTERNS:
        match = pattern.match(text)
        if not match:
            continue
        parts = [int(group) for group in match.groups()]
        try:
            if len(parts) == 3:
                return date(parts[0], parts[1], parts[2])
            if len(parts) == 2:
                return date(parts[0], parts[1], 1)
        except ValueError:
            return None
    return None


def _date_key(value: date, grain: str) -> str:
    if grain == "day":
        return value.isoformat()
    if grain == "month":
        return f"{value.year:04d}-{value.month:02d}"
    if grain == "quarter":
        quarter = (value.month - 1) // 3 + 1
        return f"{value.year:04d}Q{quarter}"
    return f"{value.year:04d}"


def _validate_plan(plan: Any) -> tuple[dict, Optional[dict]]:
    if not isinstance(plan, dict):
        return {}, _fail(INVALID_PLAN, "查询计划必须是对象")
    action = str(plan.get("action") or "").strip().lower()
    if action not in ACTIONS:
        return {}, _fail(
            INVALID_PLAN,
            f"action 只支持 {'/'.join(ACTIONS)}",
            reason_code_detail="unknown_action",
        )
    filters = plan.get("filters") or []
    if not isinstance(filters, list):
        return {}, _fail(INVALID_PLAN, "filters 必须是数组")
    for item in filters:
        if not isinstance(item, dict):
            return {}, _fail(INVALID_PLAN, "filters 项必须是对象")
        operator = str(item.get("operator") or "=").strip()
        if operator not in OPERATORS:
            return {}, _fail(INVALID_PLAN, f"不支持的过滤操作: {operator}")
    limit = plan.get("limit")
    if limit is None:
        limit = DEFAULT_ROWS_LIMIT
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        return {}, _fail(INVALID_PLAN, "limit 必须是整数")
    if not 1 <= limit <= MAX_ROWS:
        return {}, _fail(INVALID_PLAN, f"limit 必须在 1..{MAX_ROWS}")
    aggregate = plan.get("aggregate")
    if aggregate is not None:
        aggregate = str(aggregate).strip().lower()
        if aggregate not in AGGREGATES:
            return {}, _fail(INVALID_PLAN, f"不支持的聚合: {aggregate}")
    grain = plan.get("date_grain")
    if grain is not None:
        grain = str(grain).strip().lower()
        if grain not in DATE_GRAINS:
            return {}, _fail(INVALID_PLAN, f"不支持的时间粒度: {grain}")
    return {
        "action": action,
        "filters": filters,
        "aggregate": aggregate,
        "metric": str(plan.get("metric") or "").strip(),
        "group_by": str(plan.get("group_by") or "").strip(),
        "order_by": plan.get("order_by") if isinstance(plan.get("order_by"), dict) else None,
        "limit": limit,
        "date_column": str(plan.get("date_column") or "").strip(),
        "date_grain": grain or "month",
    }, None


def _column_index(document: TableDocument, name: str) -> tuple[int, Optional[dict]]:
    if not name:
        return -1, _fail(INVALID_PLAN, "缺少列名")
    if name in document.headers:
        return document.headers.index(name), None
    folded = {str(h).casefold(): i for i, h in enumerate(document.headers)}
    index = folded.get(name.casefold())
    if index is None:
        return -1, _fail(
            INVALID_PLAN,
            f"列不存在: {name}",
            available_columns=list(document.headers),
        )
    return index, None


def _match_filter(cell: Any, operator: str, expected: str) -> bool:
    actual_text = str(cell or "").strip()
    if operator == "contains":
        return expected.casefold() in actual_text.casefold()
    actual_number = parse_decimal(cell)
    expected_number = parse_decimal(expected)
    if actual_number is not None and expected_number is not None:
        if operator == "=":
            return actual_number == expected_number
        if operator == "!=":
            return actual_number != expected_number
        if operator == ">":
            return actual_number > expected_number
        if operator == ">=":
            return actual_number >= expected_number
        if operator == "<":
            return actual_number < expected_number
        if operator == "<=":
            return actual_number <= expected_number
    if operator == "=":
        return actual_text.casefold() == expected.casefold()
    if operator == "!=":
        return actual_text.casefold() != expected.casefold()
    if operator in (">", ">=", "<", "<="):
        # 非数值不做大小比较（不猜日期/字符串排序语义）
        return False
    return False


def _filtered_rows(
    document: TableDocument, filters: list[dict],
) -> tuple[list[tuple[int, list[str]]], Optional[dict]]:
    prepared: list[tuple[int, str, str]] = []
    for item in filters:
        index, error = _column_index(document, str(item.get("column") or ""))
        if error:
            return [], error
        prepared.append((index, str(item.get("operator") or "="), str(item.get("value") or "")))
    matched: list[tuple[int, list[str]]] = []
    for row_index, row in enumerate(document.rows):
        ok = True
        for index, operator, expected in prepared:
            cell = row[index] if index < len(row) else ""
            if not _match_filter(cell, operator, expected):
                ok = False
                break
        if ok:
            matched.append((row_index, row))
    return matched, None


def _sort_rows(
    matched: list[tuple[int, list[str]]], order_by: Optional[dict],
    document: TableDocument,
) -> tuple[list[tuple[int, list[str]]], Optional[dict]]:
    if not order_by:
        return matched, None
    index, error = _column_index(document, str(order_by.get("column") or ""))
    if error:
        return matched, error
    direction = str(order_by.get("direction") or "desc").strip().lower()
    if direction not in ("asc", "desc"):
        return matched, _fail(INVALID_PLAN, "order_by.direction 只支持 asc/desc")

    def key(item: tuple[int, list[str]]):
        row = item[1]
        cell = row[index] if index < len(row) else ""
        number = parse_decimal(cell)
        if number is not None:
            return (0, number, "")
        text = str(cell or "")
        return (1, Decimal(0), text.casefold())

    return sorted(matched, key=key, reverse=(direction == "desc")), None


def _project_rows(
    matched: list[tuple[int, list[str]]], document: TableDocument,
    limit: int,
) -> dict:
    columns = _column_meta(document)
    range_start = matched[0][0] + 1 if matched else 0
    range_end = matched[-1][0] + 1 if matched else 0
    return {
        "ok": True,
        "columns": columns,
        "rows": [list(row) for _, row in matched[:limit]],
        "row_count": min(len(matched), limit),
        "matched_row_count": len(matched),
        "matched_row_range": {"start": range_start, "end": range_end},
        "source": _source(document),
    }


def _source(document: TableDocument) -> dict:
    return {
        "file_name": document.sheet_name,
        "sheet": document.sheet_name,
        "table_index": document.table_index,
        "origin": dict(document.origin),
        "fidelity": document.fidelity,
    }


def _aggregate(
    matched: list[tuple[int, list[str]]], document: TableDocument,
    plan: dict,
) -> tuple[dict, Optional[dict]]:
    aggregate = plan["aggregate"] or "count"
    metric_index = -1
    if aggregate != "count":
        if not plan["metric"]:
            return {}, _fail(INVALID_PLAN, f"{aggregate} 需要 metric 列")
        metric_index, error = _column_index(document, plan["metric"])
        if error:
            return {}, error
        numbers = [
            parse_decimal(row[metric_index]) for _, row in matched
            if metric_index < len(row) and parse_decimal(row[metric_index]) is not None
        ]
        if not numbers:
            return {}, _fail(
                TABLE_NOT_ANSWERABLE,
                f"列「{plan['metric']}」没有可聚合的数值",
            )
    group_index = -1
    if plan["group_by"]:
        group_index, error = _column_index(document, plan["group_by"])
        if error:
            return {}, error

    def value_for(rows: list[tuple[int, list[str]]]) -> Any:
        if aggregate == "count":
            return len(rows)
        values = [
            parse_decimal(row[metric_index]) for _, row in rows
            if metric_index < len(row) and parse_decimal(row[metric_index]) is not None
        ]
        if not values:
            return None
        if aggregate == "sum":
            return sum(values, Decimal(0))
        if aggregate == "avg":
            return sum(values, Decimal(0)) / Decimal(len(values))
        if aggregate == "min":
            return min(values)
        return max(values)

    if group_index < 0:
        value = value_for(matched)
        metric_meta = (
            _column_meta(document)[metric_index]
            if metric_index >= 0 else None
        )
        return {
            "ok": True,
            "columns": [{
                "name": aggregate,
                "display_name": (
                    f"{aggregate}({document.headers[metric_index]})"
                    if metric_index >= 0 else f"{aggregate}(*)"
                ),
                "unit": metric_meta["unit"] if metric_meta else "",
                "data_type": "number",
            }],
            "rows": [[_render_decimal(value)]],
            "row_count": 1,
            "matched_row_count": len(matched),
            "matched_row_range": {
                "start": matched[0][0] + 1 if matched else 0,
                "end": matched[-1][0] + 1 if matched else 0,
            },
            "source": _source(document),
        }, None

    groups: dict[str, list[tuple[int, list[str]]]] = {}
    for item in matched:
        row = item[1]
        key = str(row[group_index] if group_index < len(row) else "")
        groups.setdefault(key, []).append(item)
    if len(groups) > MAX_GROUPS:
        return {}, _fail(
            UNSUPPORTED_OPERATION,
            f"分组数 {len(groups)} 超过上限 {MAX_GROUPS}",
        )
    group_meta = _column_meta(document)[group_index]
    metric_meta = _column_meta(document)[metric_index] if metric_index >= 0 else None
    rows = sorted(
        ([key, _render_decimal(value_for(items))] for key, items in groups.items()),
        key=lambda pair: str(pair[0]),
    )
    return {
        "ok": True,
        "columns": [
            {**group_meta, "name": "group_key"},
            {
                "name": aggregate,
                "display_name": (
                    f"{aggregate}({document.headers[metric_index]})"
                    if metric_index >= 0 else f"{aggregate}(*)"
                ),
                "unit": metric_meta["unit"] if metric_meta else "",
                "data_type": "number",
            },
        ],
        "rows": rows,
        "row_count": len(rows),
        "matched_row_count": len(matched),
        "matched_row_range": {
            "start": matched[0][0] + 1 if matched else 0,
            "end": matched[-1][0] + 1 if matched else 0,
        },
        "source": _source(document),
    }, None


def _trend(
    matched: list[tuple[int, list[str]]], document: TableDocument,
    plan: dict,
) -> tuple[dict, Optional[dict]]:
    if not plan["date_column"]:
        return {}, _fail(INVALID_PLAN, "trend 需要 date_column")
    date_index, error = _column_index(document, plan["date_column"])
    if error:
        return {}, error
    metric_index = -1
    if (plan["aggregate"] or "sum") != "count":
        if not plan["metric"]:
            return {}, _fail(INVALID_PLAN, "trend 的聚合需要 metric 列")
        metric_index, error = _column_index(document, plan["metric"])
        if error:
            return {}, error
    aggregate = plan["aggregate"] or "sum"
    buckets: dict[str, list[Decimal]] = {}
    matched_indices: list[int] = []
    for row_index, row in matched:
        parsed = _parse_date(row[date_index] if date_index < len(row) else "")
        if parsed is None:
            continue
        key = _date_key(parsed, plan["date_grain"])
        if metric_index >= 0:
            number = parse_decimal(row[metric_index] if metric_index < len(row) else "")
            if number is None:
                continue
            buckets.setdefault(key, []).append(number)
        else:
            buckets.setdefault(key, []).append(Decimal(1))
        matched_indices.append(row_index)
    if not buckets:
        return {}, _fail(
            UNSUPPORTED_OPERATION,
            "日期列没有可解析的时间值",
        )
    rows: list[list[Any]] = []
    for key in sorted(buckets):
        values = buckets[key]
        if aggregate == "count":
            value = Decimal(len(values))
        elif aggregate == "sum":
            value = sum(values, Decimal(0))
        elif aggregate == "avg":
            value = sum(values, Decimal(0)) / Decimal(len(values))
        elif aggregate == "min":
            value = min(values)
        else:
            value = max(values)
        rows.append([key, _render_decimal(value)])
    metric_meta = _column_meta(document)[metric_index] if metric_index >= 0 else None
    return {
        "ok": True,
        "columns": [
            {"name": "period", "display_name": f"期间（{plan['date_grain']}）",
             "unit": "", "data_type": "string"},
            {
                "name": aggregate,
                "display_name": (
                    f"{aggregate}({document.headers[metric_index]})"
                    if metric_index >= 0 else f"{aggregate}(*)"
                ),
                "unit": metric_meta["unit"] if metric_meta else "",
                "data_type": "number",
            },
        ],
        "rows": rows[:MAX_ROWS],
        "row_count": min(len(rows), MAX_ROWS),
        "matched_row_count": len(matched_indices),
        "matched_row_range": {
            "start": min(matched_indices) + 1 if matched_indices else 0,
            "end": max(matched_indices) + 1 if matched_indices else 0,
        },
        "source": _source(document),
    }, None


def _render_decimal(value: Optional[Decimal]) -> Optional[str]:
    if value is None:
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def query_table(document: TableDocument, plan: Any) -> dict:
    """执行一份受限查询计划；失败返回 ``table_not_answerable`` 等稳定原因码。"""
    if document.fidelity != FIDELITY_VERIFIED:
        return _fail(
            TABLE_NOT_ANSWERABLE,
            "该表格未通过可信度检查，不能进行数值问表",
            fidelity=document.fidelity,
            reasons=list(document.reasons or []),
        )
    if not document.rows or not document.headers:
        return _fail(TABLE_NOT_ANSWERABLE, "表格没有可查询的数据行")

    normalized, error = _validate_plan(plan)
    if error:
        return error

    matched, error = _filtered_rows(document, normalized["filters"])
    if error:
        return error
    if not matched:
        return _fail(
            TABLE_NOT_ANSWERABLE,
            "没有满足筛选条件的行",
            matched_row_count=0,
        )

    if normalized["action"] == "aggregate":
        result, error = _aggregate(matched, document, normalized)
        return error or result
    if normalized["action"] == "trend":
        result, error = _trend(matched, document, normalized)
        return error or result

    ordered, error = _sort_rows(matched, normalized["order_by"], document)
    if error:
        return error
    return _project_rows(ordered, document, normalized["limit"])


__all__ = [
    "ACTIONS",
    "AGGREGATES",
    "DATE_GRAINS",
    "INVALID_PLAN",
    "OPERATORS",
    "TABLE_NOT_ANSWERABLE",
    "UNSUPPORTED_OPERATION",
    "parse_decimal",
    "query_table",
]
