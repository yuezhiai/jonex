# -*- coding: utf-8 -*-
"""日期谓词口径校验（生成后、执行前）。

两类确定性错误（模型在“截至某日”与“某月”上稳定/半稳定犯）：

1. **格式矛盾**：日期列的值是 `YYYY-MM-DD`，SQL 却写 `c1 LIKE '%11月%'`——
   永远匹配 0 行；给反馈重写（改用日期范围）。
2. **口径矛盾**：问题时间窗是**单日**（“截至 2026-11-19”“最新日期”），SQL 对
   日期列用 `<=` / `<` / `>=` / `>` / `BETWEEN`——会把历史日期一起纳入（日度
   快照表一行为一家分公司的一天）；给反馈重写（改用等值或 MAX 子查询）。

fail-open：解析失败 / 没有日期列 / 没有日期谓词 → 不拦截。校验只读 AST、
不执行 SQL；重试失败后的处置由调用方决定。
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

import sqlglot
from sqlglot import exp

from ..metrics.time_hint import TimeHint

_DIALECTS = {
    "postgres": "postgres",
    "postgresql": "postgres",
    "mysql": "mysql",
    "sqlserver": "tsql",
    "mssql": "tsql",
    "sqlite": "sqlite",
    "oracle": "oracle",
    "": None,
}
_MONTH_YEAR_TEXT = re.compile(r"\d{1,2}\s*月|\d{4}\s*年")
_RANGE_COMPARISONS = (exp.LTE, exp.LT, exp.GTE, exp.GT, exp.Between)


def _column_name(node) -> str:
    if isinstance(node, exp.Column):
        return str(node.name or "")
    if isinstance(node, exp.Paren):
        return _column_name(node.this)
    if isinstance(node, exp.Cast):
        return _column_name(node.this)
    if isinstance(node, exp.Nullif):
        return _column_name(node.this)
    if isinstance(node, exp.Trim):
        return _column_name(node.this)
    if isinstance(node, exp.Anonymous) and str(
            node.name or "").upper() in {"TRIM", "NULLIF"}:
        for arg in node.expressions or []:
            column = _column_name(arg)
            if column:
                return column
    return ""


def _literal_text(node) -> str:
    if isinstance(node, exp.Literal):
        return str(node.this or "")
    if isinstance(node, exp.Paren):
        return _literal_text(node.this)
    return ""


def date_predicate_violation(
    sql: str,
    *,
    engine: str = "",
    date_columns: Iterable[str] = (),
    question_time: Optional[TimeHint] = None,
) -> str:
    """返回第一条违规原因（空串=通过）。"""
    columns = {
        str(column).strip().casefold()
        for column in (date_columns or [])
        if str(column or "").strip()
    }
    if not sql or not columns:
        return ""
    try:
        tree = sqlglot.parse_one(str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    single_day = bool(
        question_time is not None
        and question_time.time_from
        and question_time.time_from == question_time.time_to
    )
    single_value = question_time.time_from if single_day else ""
    for node in tree.walk():
        if isinstance(node, exp.Like):
            if _column_name(node.this).casefold() not in columns:
                continue
            pattern = _literal_text(node.expression)
            if pattern and _MONTH_YEAR_TEXT.search(pattern):
                return (
                    f"日期列是 YYYY-MM-DD 格式（如 2026-11-01），不能用 "
                    f"LIKE {pattern!r}；请改用日期范围，例如 "
                    f"日期 >= '2026-11-01' AND 日期 < '2026-12-01'"
                )
            continue
        if not single_day or not isinstance(node, _RANGE_COMPARISONS):
            continue
        if _column_name(node.this).casefold() in columns:
            return (
                f"问题要求 {single_value} 当日（该表一行为一家分公司的一天）；"
                f"日期过滤请用 日期 = '{single_value}'（或 = (SELECT MAX(日期) …)），"
                f"不要用 <= / < / >= / > / BETWEEN 把历史日期一起纳入"
            )
    return ""


_LATEST_WORD = re.compile(r"最新")


def _has_date_predicate(tree, columns: set[str]) -> bool:
    """SQL 是否把日期列谓词化（过滤/取最大/取最新行）。"""
    scopes = [node for node in tree.walk()
              if isinstance(node, (exp.Where, exp.Having, exp.Qualify))]
    for join in tree.find_all(exp.Join):
        on = join.args.get("on")
        if on is not None:
            scopes.append(on)
    for node in scopes:
        for sub in node.walk():
            if (isinstance(sub, exp.Column)
                    and _column_name(sub).casefold() in columns):
                return True
    for node in tree.walk():
        if (isinstance(node, (exp.Max, exp.Min))
                and _column_name(node.this).casefold() in columns):
            return True
    for select in tree.find_all(exp.Select):
        order = select.args.get("order")
        limit = select.args.get("limit")
        if not order or not limit:
            continue
        for ordered in order.expressions:
            if _column_name(getattr(ordered, "this", ordered)).casefold() in columns:
                return True
    return False


def latest_date_violation(
    sql: str,
    *,
    engine: str = "",
    question: str = "",
    date_columns: Iterable[str] = (),
    coverage: Optional[dict] = None,
    column_tables: Optional[dict] = None,
) -> str:
    """问题含“最新”且表有日期列：SQL 必须按日期列取最新一天。

    真机（题 99）：“其最新AUM分别是多少” → 跨表 join 之后没有任何日期条件，
    把 35 家分公司 × 多天的 AUM 全带出来。单日快照表（覆盖 from==to）本身
    只有一天，不要求谓词。

    反馈里带**具体列名与所属表**（`column_tables` 由调用方从 coverage /
    跨表列清单构建），模型照抄即可，不必猜“日期”是哪个物理列。
    """
    text = str(question or "")
    raw_columns = [
        str(column).strip()
        for column in (date_columns or ())
        if str(column or "").strip()
    ]
    columns = {column.casefold() for column in raw_columns}
    if not sql or not columns or not _LATEST_WORD.search(text):
        return ""
    if isinstance(coverage, dict):
        cover_from = str(coverage.get("from") or "").strip()
        cover_to = str(coverage.get("to") or "").strip()
        if cover_from and cover_from == cover_to:
            return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    if _has_date_predicate(tree, columns):
        return ""
    templates: list[str] = []
    for column in raw_columns:
        table = str((column_tables or {}).get(column) or "").strip()
        if table:
            templates.append(
                f"{column} = (SELECT MAX({column}) FROM {table})")
        else:
            templates.append(f"{column} = (SELECT MAX({column}) FROM 本表)")
    return (
        "问题问的是“最新”的数值：请先用日期列取最新一天再过滤，例如 "
        + "；".join(templates)
        + "（或 ORDER BY 日期列 DESC LIMIT 1），否则会把历史多天的记录一起带出来"
    )


_TIME_DIFF_WORDS = re.compile(
    r"时长|平均|多久|相差|差多少|总时长|停留|暂停|间隔|卡了|历时|耗时"
    r"|趋势|每周|按周|按月|日度|月度|走势")
_TIMESTAMP_TYPES = {"TIMESTAMP", "TIMESTAMPTZ", "DATETIME", "DATE"}


def _cast_target(node) -> str:
    to = node.args.get("to")
    return str(to).upper() if to is not None else ""


def time_cast_violation(
    sql: str,
    *,
    engine: str = "",
    question: str = "",
    text_time_columns: Iterable[str] = (),
) -> str:
    """时间差类问题：文本时间列不能裸 `::timestamp`（空串会炸，题 9）。

    已清洗（`NULLIF/TRIM/COALESCE` 包裹，或同列 `<> ''` / `IS NOT NULL`）放行。
    """
    text = str(question or "")
    columns = {
        str(column).strip().casefold()
        for column in (text_time_columns or ())
        if str(column or "").strip()
    }
    if not sql or not columns or not _TIME_DIFF_WORDS.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""

    # 只有 `col <> ''`（或 NULLIF/TRIM 包裹）能排除空串；`IS NOT NULL` 不排除。
    # 按“该列在 SQL 任意位置已清洗”判定（模型可能只在部分 Cast 上包 NULLIF）。
    cleaned: set[str] = set()
    sql_text = str(sql)
    for column in columns:
        pattern = re.compile(
            rf"NULLIF\s*\(\s*(?:TRIM\s*\(\s*)?{re.escape(column)}\b"
            rf"|{re.escape(column)}\s*<>\s*''",
            re.IGNORECASE,
        )
        if pattern.search(sql_text):
            cleaned.add(column)
    for node in tree.walk():
        if isinstance(node, exp.NEQ):
            column = _column_name(node.this)
            if column and _literal_text(node.expression) == "":
                cleaned.add(column.casefold())

    for node in tree.walk():
        if not isinstance(node, exp.Cast):
            continue
        if _cast_target(node) not in _TIMESTAMP_TYPES:
            continue
        inner = node.this
        if isinstance(inner, (exp.Nullif, exp.Coalesce)):
            continue
        if isinstance(inner, exp.Anonymous) and str(
                inner.name or "").upper() in {"TRIM", "NULLIF"}:
            continue
        column = _column_name(inner)
        if (column and column.casefold() in columns
                and column.casefold() not in cleaned):
            return (
                f"时间列 {column} 是文本且可能含空串：请先清洗再转时间"
                f"（如 NULLIF(TRIM({column}), '')::timestamp），或在 WHERE 里"
                f"过滤 {column} <> ''（IS NOT NULL 不足以排除空串）；"
                f"不要直接 {column}::timestamp"
            )
    return ""


_DURATION_WORDS = re.compile(r"时长|停留|平均|多久|耗时|历时")
_NOW_WORDS = re.compile(r"\bnow\s*\(|current_timestamp", re.IGNORECASE)


_STUCK_WORDS = re.compile(r"卡了|卡单|在制|没出站|未出站|没出来|未出来")


def negative_duration_violation(
    sql: str, *, engine: str = "", question: str = "",
    time_columns: Iterable[str] = (),
) -> str:
    """时间差类问题必须剔除「出站早于进站」的负时长（题 7）。"""
    text = str(question or "")
    columns = {
        str(column).strip().casefold()
        for column in (time_columns or ())
        if str(column or "").strip()
    }
    if (not sql or not columns or not _DURATION_WORDS.search(text)
            or _STUCK_WORDS.search(text)):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    for node in tree.walk():
        if not isinstance(node, (exp.GTE, exp.GT)):
            continue
        left = _column_name(node.this)
        right = _column_name(node.expression)
        if (left.casefold() in columns and right.casefold() in columns
                and left != right):
            return ""
    return (
        "问题问的是停留/时长：请剔除出站早于进站的负时长记录，"
        "加 `out_time >= in_time`（或 out_time > in_time）过滤后再计算"
    )


def now_based_duration_violation(
    sql: str, *, engine: str = "", question: str = "",
) -> str:
    """卡单/在制时长应以数据截止时间为基准，不要用 NOW()（题 8）。"""
    text = str(question or "")
    if not sql or not _DURATION_WORDS.search(text):
        return ""
    if not _NOW_WORDS.search(str(sql)):
        return ""
    return (
        "卡单/停留时长请以**数据截止时间**为基准（如 `(SELECT MAX(in_time) "
        "FROM 表)`，或表覆盖截止日期），不要用 NOW()/CURRENT_TIMESTAMP —— "
        "数据是历史快照，NOW() 会把时长算到今天"
    )


def patch_time_casts(sql: str, *, time_columns: Iterable[str] = ()) -> str:
    """把裸 `col::timestamp` 确定性包成 `NULLIF(TRIM(col), '')::timestamp`。

    只处理文本时间列，且不触碰已包 NULLIF/TRIM 的位置（`NULLIF(TRIM(cX)…`
    内没有 `cX::timestamp` 相邻片段）。返回空串 = 无需补丁。
    """
    columns = [
        str(column).strip()
        for column in (time_columns or ())
        if str(column or "").strip()
    ]
    if not sql or not columns:
        return ""
    patched = str(sql)
    for column in columns:
        patched = re.sub(
            rf"\b{re.escape(column)}\s*::\s*timestamp\b",
            f"NULLIF(TRIM({column}), '')::timestamp",
            patched, flags=re.IGNORECASE,
        )
    return patched if patched != str(sql) else ""


__all__ = ["date_predicate_violation", "latest_date_violation",
           "time_cast_violation", "negative_duration_violation",
           "now_based_duration_violation", "patch_time_casts"]
