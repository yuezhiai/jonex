# -*- coding: utf-8 -*-
"""阶段一：semantic 发布前的确定性 verified query 回归（方案 §9.5）。

发布 shadow 表后、active 切换前，把该知识库在 semantic 数据源上登记的
active verified query 改写表名（稳定逻辑表 → shadow 表）后执行：

```text
问句 → 已登记 SQL → 执行 shadow → 确定性结果摘要
  → 与登记的 expected_summary 比较（只比较登记了的键）
```

硬边界：

- 执行失败、SQL 无法解析或改写失败、登记摘要不一致 → 阻断切换，旧 active 不变；
- 参数无法从登记问句抽出 → 跳过（记录 `params_not_extracted`），不阻断；
- 没登记 `expected_summary` 的查询只校验「可执行」，不猜期望值；
- 摘要只包含列、行数、首行、数值列合计和结果哈希，避免逐单元格断言。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable, Iterable

try:  # 与 guard / result_units 同口径：sqlglot 是既有依赖
    import sqlglot
    from sqlglot import exp
except ImportError:  # pragma: no cover
    sqlglot = None
    exp = None

from . import verified

#: 结果哈希覆盖的最大行数（足够识别漂移，又不为超大结果做全量哈希）。
_HASH_ROWS = 1000

SUMMARY_KEYS = ("columns", "row_count", "first_row", "totals", "hash")


def _canonical(value: Any) -> Any:
    """结果值的确定性表示：Decimal 去尾零、日期 ISO、其余保持标量。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal):
        try:
            return format(value.normalize(), "f")
        except (InvalidOperation, ValueError):  # pragma: no cover
            return str(value)
    if isinstance(value, float):
        return format(value, ".15g")
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value)


def _numeric(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, float):
        return Decimal(str(value))
    return None


def result_summary(
    columns: Iterable[Any], rows: Iterable[Iterable[Any]], *,
    hash_rows: int = _HASH_ROWS,
) -> dict:
    """确定性结果摘要：列、行数、首行、数值列合计、结果哈希。"""
    names = [str(column) for column in columns or []]
    row_list = [list(row or []) for row in rows or []]
    canonical_rows = [
        [_canonical(value) for value in row] for row in row_list
    ]
    totals: dict[str, str] = {}
    for index, name in enumerate(names):
        values = [
            row[index] for row in row_list if index < len(row)
        ]
        numbers = [
            number for number in (_numeric(value) for value in values)
            if number is not None
        ]
        if not numbers or len(numbers) != sum(
            1 for value in values if value is not None
        ):
            continue
        total = sum(numbers, Decimal(0))
        totals[name] = _canonical(total)

    digest_payload = {
        "columns": names,
        "row_count": len(canonical_rows),
        "rows": canonical_rows[:max(0, int(hash_rows))],
    }
    digest = hashlib.sha256(
        json.dumps(digest_payload, ensure_ascii=False, sort_keys=True)
        .encode("utf-8")
    ).hexdigest()
    return {
        "columns": names,
        "row_count": len(canonical_rows),
        "first_row": canonical_rows[0] if canonical_rows else None,
        "totals": totals,
        "hash": digest,
    }


def compare_summary(expected: dict, actual: dict) -> list[str]:
    """返回不一致的摘要键（只比较 expected 里出现的键；空期望 = 不比较）。"""
    expected = expected if isinstance(expected, dict) else {}
    diffs: list[str] = []
    for key in SUMMARY_KEYS:
        if key in expected and expected.get(key) != (actual or {}).get(key):
            diffs.append(key)
    return diffs


def rewrite_table_refs(
    sql: str, mapping: dict[str, str], *, engine: str = "postgres",
) -> str | None:
    """把 SQL 里的稳定逻辑表名换成 shadow 表名；解析失败返回 None。

    只替换表名部分，保留 schema 前缀（shadow 与 active 同 schema）和别名。
    """
    if not sqlglot:
        return None
    dialect = "postgres" if (engine or "").lower() in (
        "postgres", "postgresql") else None
    try:
        tree = sqlglot.parse_one(str(sql or ""), read=dialect)
    except Exception:  # noqa: BLE001 —— 解析失败由调用方按阻断处理
        return None
    if tree is None:
        return None
    by_name = {
        str(key).casefold(): str(value) for key, value in (mapping or {}).items()
    }
    changed = False
    for table in tree.find_all(exp.Table):
        target = by_name.get(str(table.name or "").casefold())
        if not target:
            continue
        table.set("this", exp.to_identifier(target))
        changed = True
    return tree.sql(dialect=dialect) if changed else str(sql)


def _expected_detail(expected: dict, diffs: list[str]) -> dict:
    expected = expected if isinstance(expected, dict) else {}
    return {key: expected.get(key) for key in diffs}


def _actual_detail(actual: dict, diffs: list[str]) -> dict:
    return {key: (actual or {}).get(key) for key in diffs}


async def run_verified_regression(
    queries: Iterable[dict],
    execute: Callable[[str], Awaitable[tuple[list[Any], list[list[Any]]]]],
    *,
    mapping: dict[str, str],
    engine: str = "postgres",
) -> dict:
    """在 shadow 上跑登记的 verified query；返回检查结论（不抛业务异常）。

    `execute(sql)` 由调用方提供（服务层用发布事务内的内部连接），返回
    `(columns, rows)`。失败只收集，供发布层决定是否阻断。
    """
    query_list = [
        query for query in (queries or []) if isinstance(query, dict)
    ]
    if not query_list:
        return {"checked": 0, "passed": 0, "failed": [], "skipped": []}

    failed: list[dict] = []
    skipped: list[dict] = []
    passed = 0
    for query in query_list:
        query_id = str(query.get("id") or "")
        name = str(query.get("name") or "")
        values = None
        for question in query.get("questions") or []:
            values = verified.extract_params(question, query.get("params") or [])
            if values is not None:
                break
        if values is None:
            skipped.append({"id": query_id, "name": name,
                            "reason": "params_not_extracted"})
            continue
        try:
            sql = verified.render_template(
                query.get("sql_template") or "", query.get("params") or [],
                values)
        except ValueError as exc:
            failed.append({"id": query_id, "name": name,
                           "reason": f"render_failed: {exc}"})
            continue
        rewritten = rewrite_table_refs(sql, mapping, engine=engine)
        if rewritten is None:
            failed.append({"id": query_id, "name": name, "sql": sql,
                           "reason": "sql_unparsed"})
            continue
        try:
            columns, rows = await execute(rewritten)
        except Exception as exc:  # noqa: BLE001 —— 单条失败不打断其它查询
            failed.append({
                "id": query_id, "name": name, "sql": rewritten,
                "reason": f"exec_failed: {type(exc).__name__}: {exc}",
            })
            continue
        actual = result_summary(columns, rows)
        expected = query.get("expected_summary") or {}
        diffs = compare_summary(expected, actual)
        if diffs:
            failed.append({
                "id": query_id, "name": name, "sql": rewritten,
                "reason": "summary_mismatch", "diffs": diffs,
                "expected": _expected_detail(expected, diffs),
                "actual": _actual_detail(actual, diffs),
            })
        else:
            passed += 1
    return {
        "checked": len(query_list),
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
    }


__all__ = [
    "SUMMARY_KEYS",
    "compare_summary",
    "result_summary",
    "rewrite_table_refs",
    "run_verified_regression",
]
