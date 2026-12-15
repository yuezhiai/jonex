# -*- coding: utf-8 -*-
"""复合口径校验（生成后、执行前）：期初/期末与增幅类问句。

模型对两类业务口径的翻译不稳定（真机：题 15/16 用 `MAX(指标)-MIN(指标)`
（极值差）冒充“期末−期初”；题 95 用绝对差冒充“增幅”）：

1. 问题含期初/期末 + SQL 对同一指标做 `MAX(x)-MIN(x)` → 违规
   （应按日期排序取首末记录再相减）；
2. 问题含增幅/增长率/增速/涨幅 + SQL 只有减法、没有任何除法 → 违规
   （应 `(期末-期初)/期初`）。

fail-open：解析失败 / 无匹配 → 不拦截；重试失败后的处置由调用方决定。
"""
from __future__ import annotations

import re
from typing import Iterable

import sqlglot
from sqlglot import exp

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
_BEGIN_END = re.compile(r"期初|期末|月初|月末|年初|年末|首日|末日")
_GROWTH = re.compile(r"增幅|增长率|增速|涨幅")
#: 波动/稳定类问的是增速区间的极差，不是比例，不能用“增幅必须带除法”拦。
_FLUCTUATION = re.compile(r"波动|稳定|差距|极差|区间")


def _is_func(node, func) -> bool:
    if isinstance(node, func):
        return True
    if isinstance(node, exp.Paren):
        return _is_func(node.this, func)
    return False


def metric_semantics_violation(
    sql: str, *, engine: str = "", question: str = "",
) -> str:
    """返回违规原因（空串=通过）。"""
    text = str(question or "")
    if not sql or not text:
        return ""
    if not (_BEGIN_END.search(text) or _GROWTH.search(text)):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()),
        )
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    if _BEGIN_END.search(text):
        for node in tree.walk():
            if not isinstance(node, exp.Sub):
                continue
            left, right = node.this, node.expression
            extreme = (
                (_is_func(left, exp.Max) and _is_func(right, exp.Min))
                or (_is_func(left, exp.Min) and _is_func(right, exp.Max))
            )
            if extreme:
                return (
                    "问题问的是期初到期末的变化：请按日期排序取首末记录再相减"
                    "（如 期末值 = 按日期降序第一行的指标、期初值 = 升序第一行，"
                    "或 ARRAY_AGG(指标 ORDER BY 日期)[1]），"
                    "不要用 MAX(指标) - MIN(指标) 的极值差"
                )
        # 只取一端的形状（题 15：ORDER BY 日期 ASC LIMIT 1 只返回期初）。
        # 只对“变化”语义生效；“期末净资产是多少”这类单值问题不拦。
        if "变化" in text or ("期初" in text and "期末" in text):
            top = tree if isinstance(tree, exp.Select) else getattr(tree, "this", None)
            has_sub = any(isinstance(node, exp.Sub) for node in tree.walk())
            has_extreme = any(
                isinstance(node, (exp.Max, exp.Min)) for node in tree.walk())
            if (isinstance(top, exp.Select) and top.args.get("order") is not None
                    and not has_sub and not has_extreme):
                return (
                    "问题问的是期初到期末的变化：请返回期初值、期末值和变化量"
                    "（按日期排序取首末记录，如 ARRAY_AGG(指标 ORDER BY 日期)[1]），"
                    "不要只取一端（ORDER BY 日期 LIMIT 1）"
                )
    if _FLUCTUATION.search(text):
        lowered = str(sql).casefold()
        if "stddev" in lowered or "variance" in lowered:
            return (
                "问题问的是波动/稳定（增速区间）：请用 同比增速的最大值 - 最小值"
                "（极差/区间）比较，不要用标准差"
            )
        # 单列 MAX-MIN 恒为 0（题 71：增速分布在多个年份列，应对各列取极差）。
        # 例外：`unnest(ARRAY[c14,…,c19])` 把多列展开成值列后做 MAX-MIN 是
        # 合法的跨列极差（题 72 的正确写法），不能按“同列相减”拦。
        has_unnest = "unnest" in str(sql).casefold()
        if not has_unnest:
            for node in tree.walk():
                if not isinstance(node, exp.Sub):
                    continue
                left, right = node.this, node.expression
                if not (isinstance(left, exp.Max) and isinstance(right, exp.Min)):
                    continue
                if not (isinstance(left.this, exp.Column)
                        and isinstance(right.this, exp.Column)):
                    continue
                if (_column_name(left.this).casefold()
                        != _column_name(right.this).casefold()):
                    continue
                return (
                    "问题问的是增速波动：请按各年份增速列取极差"
                    "（GREATEST(c14,…,c19) - LEAST(c14,…,c19)，"
                    "或 unnest(ARRAY[c14,…,c19]) 后 MAX-MIN），"
                    "不要对单个年份列做 MAX-MIN（同一列相减恒为 0）"
                )
    elif _GROWTH.search(text):
        has_sub = any(isinstance(node, exp.Sub) for node in tree.walk())
        has_div = any(isinstance(node, exp.Div) for node in tree.walk())
        if has_sub and not has_div:
            return (
                "问题问的是增幅/增速：请用 (期末值-期初值)/期初值 计算比例"
                "（或 (后值-前值)/前值），不要只返回绝对差"
            )
    return ""


_DIFF_QUESTION = re.compile(r"相差多少|差多少|相差|差距是多少")


def difference_violation(sql: str, *, engine: str = "", question: str = "") -> str:
    """问题问“相差多少/差多少”时，SQL 必须返回差值，不能只列两个值（题 28）。"""
    text = str(question or "")
    if not sql or not _DIFF_QUESTION.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    if any(isinstance(node, (exp.Sub, exp.Abs)) for node in tree.walk()):
        return ""
    return (
        "问题问的是两者的差值：请返回差值列"
        "（如 MAX(CASE WHEN 条件1 THEN 指标 END) - MAX(CASE WHEN 条件2 THEN 指标 END)，"
        "或 ABS(a - b)），不要只列出两个原始值。若需要先按类别聚合，"
        "请把 GROUP BY 放在子查询里，外层只对子查询输出的聚合别名相减，"
        "外层不要再引用原始列"
    )


_FILE_LITERAL = re.compile(r"^\s*%?b[0-9](?:\.xlsx)?%?\s*$", re.IGNORECASE)


def file_token_literal_violation(sql: str, *, engine: str = "") -> str:
    """SQL 字符串字面量里出现源文件标识（'b5' / '%b5%'）→ 违规。

    真机（题 96）：模型把 “b5公司两融余额” 的 b5 当成机构名称，写成
    `WHERE c0 LIKE '%b5%'` → 0 行/None；b5 表里机构名称的真实值是 “公司”。
    文件名只用于选表，不能当数据值过滤。
    """
    if not sql:
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    for node in tree.walk():
        if not (isinstance(node, exp.Literal) and node.is_string):
            continue
        text = str(node.this or "")
        if _FILE_LITERAL.match(text):
            token = text.strip("% ")
            return (
                f"“{token}”是源文件标识，不是表里的数据值；"
                f"请用机构名称的真实值过滤（如公司级快照 机构名称='公司'），"
                f"不要用文件名当过滤条件"
            )
    return ""


_FILE_LITERAL = re.compile(r"^\s*%?b[0-9](?:\.xlsx)?%?\s*$", re.IGNORECASE)
_GROUP_COUNT = re.compile(r"归属最多|数量最多|家数最多")


def group_count_violation(sql: str, *, engine: str = "", question: str = "") -> str:
    """问题问“归属最多/数量最多”时，SQL 必须是 GROUP BY + COUNT 的 TopN。

    真机（题 99）：模型写成 `WHERE c4 = (SELECT c4 ... LIMIT 1)`（取排名第一的
    营业部所属分公司），既不是“归属最多”，也丢掉了计数。
    """
    text = str(question or "")
    if not sql or not _GROUP_COUNT.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    has_group = any(isinstance(node, exp.Group) for node in tree.walk())
    has_count = any(isinstance(node, exp.Count) for node in tree.walk())
    if has_group and has_count:
        return ""
    return (
        "问题问的是“归属最多/数量最多”（按数量取 TopN）：请按归属列 GROUP BY 并用 "
        "COUNT(*) 统计，ORDER BY COUNT(*) DESC 取前 N 行并返回计数列；"
        "不要用 LIMIT 1 取单条代表行"
    )


_TOP_N_FILTER = re.compile(r"前\s*(\d{1,4})\s*(?:家|名|个|位|只)")
_MULTI_ENTITY = re.compile(r"分别|哪些|哪几家|几家")


def rank_filter_violation(sql: str, *, engine: str = "", question: str = "") -> str:
    """问题限定了“前 N 家/前 N 名”时，SQL 必须带上该数量条件。

    真机（题 99）：“综合得分前100家营业部……” → SQL 只写了 `c8 IS NOT NULL`，
    把全部营业部都算进去了（30 家分公司口径变成 35 家）。
    """
    text = str(question or "")
    if not sql or not text:
        return ""
    matches = list(_TOP_N_FILTER.finditer(text))
    if not matches:
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    numbers = {
        str(node.this)
        for node in tree.walk()
        if isinstance(node, exp.Literal) and not node.is_string
    }
    for match in matches:
        number = match.group(1)
        if str(int(number)) not in numbers and number not in numbers:
            return (
                f"问题限定了“前{number}家/前{number}名”的范围：请把数量条件写进 SQL"
                f"（如排名或得分列 <= {number}，或 ORDER BY 排名 LIMIT {number}），"
                f"不要省略"
            )
    return ""


def top_n_limit_violation(sql: str, *, engine: str = "", question: str = "") -> str:
    """问题问“分别/哪些”（多个对象）时，GROUP BY 后不能 LIMIT 1。

    真机（题 99）：按分公司 GROUP BY COUNT 之后又 `ORDER BY COUNT(*) DESC LIMIT 1`，
    只返回归属最多的一家；问题问的是“分别是多少”，要 TopN。
    """
    text = str(question or "")
    if not sql or not _MULTI_ENTITY.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    for select in tree.find_all(exp.Select):
        if select.args.get("group") is None:
            continue
        limit = select.args.get("limit")
        if limit is None:
            continue
        try:
            value = int(str(limit.expression))
        except (TypeError, ValueError):
            continue
        if value <= 1:
            return (
                "问题问的是多个对象的“分别/哪些”数值：GROUP BY 之后请返回 TopN"
                "（如 ORDER BY 计数 DESC LIMIT 10，覆盖边界并列），不要 LIMIT 1 只取一个"
            )
    return ""


_EXTREME_HIGH = re.compile(r"最高|最大")
_EXTREME_LOW = re.compile(r"最低|最小")


def extremes_pair_violation(sql: str, *, engine: str = "", question: str = "") -> str:
    """问题同时要“最高”和“最低”时，SQL 不能只返回一个 LIMIT 1。

    真机（题 17/35）：问题问“最高和最低分别是什么”，SQL 写成
    `ORDER BY 指标 DESC LIMIT 1`，只答最高、丢掉最低。
    """
    text = str(question or "")
    if not sql or not (_EXTREME_HIGH.search(text) and _EXTREME_LOW.search(text)):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    if any(isinstance(node, (exp.Union, exp.Max, exp.Min)) for node in tree.walk()):
        return ""
    top = tree if isinstance(tree, exp.Select) else getattr(tree, "this", None)
    if not isinstance(top, exp.Select):
        return ""
    # 有排序 = 单方向（DESC 只给最高、ASC 只给最低）；无论 LIMIT 1 还是 10，
    # 都覆盖不了另一端（题 35：模型写成最高 Top10，漏了最低 -5.86）。
    if top.args.get("order") is None:
        return ""
    return (
        "问题同时要“最高”和“最低”（分别/各自）：请返回两行，写成 "
        "SELECT ... ORDER BY 指标 DESC LIMIT 1 UNION ALL "
        "SELECT ... ORDER BY 指标 ASC LIMIT 1（每个 SELECT 前不要加括号），"
        "或用 MIN/MAX 两个聚合列；只按一个方向排序（即使 LIMIT 10）会漏掉另一端"
    )


_AOI_QUESTION = re.compile(r"AOI|缺陷率|不良", re.IGNORECASE)
#: AOI 缺陷数/占比类问题（含锡球/表面缺陷）：统计前默认剔除 inspection_qty=0 的异常行。
_AOI_DEFECT_QUESTION = re.compile(r"缺陷|不良|锡球|表面", re.IGNORECASE)
#: 明确要“查异常行本身”（不是剔除后统计）时豁免 inspection_qty>0 强制。
_ABNORMAL_ROWS_QUESTION = re.compile(r"异常行|检验数量为\s*0|检验数为\s*0")


def _inspection_positive_filter(node, columns: set[str]) -> bool:
    """`col > 0` / `col >= 1` / `col <> 0` / `col BETWEEN 0 AND …` 形式的行过滤。"""
    if not isinstance(node, (exp.GT, exp.GTE, exp.NEQ, exp.Between)):
        return False
    if _column_name(node.this).casefold() not in columns:
        return False
    if isinstance(node, exp.NEQ):
        return str(node.expression) in {"0", "'0'"}
    if isinstance(node, exp.GT):
        return str(node.expression) in {"0", "0.0"}
    if isinstance(node, exp.GTE):
        return str(node.expression) in {"0", "1", "0.0", "1.0"}
    low = node.args.get("low")
    return low is not None and str(low) in {"0", "0.0"}


def _and_terms(node) -> list:
    """把 AND 连接的谓词拆成叶子列表（OR 不拆，避免改变语义）。"""
    if isinstance(node, exp.And):
        return [*_and_terms(node.this), *_and_terms(node.expression)]
    return [node]


def strip_inspection_positive_filter(
    sql: str, *, engine: str = "", question: str = "",
    inspection_columns: Iterable[str] = (),
) -> str:
    """去掉 AOI 缺陷率 SQL 里的 `inspection_qty > 0` 过滤，得到「原始汇总（未清洗）」口径。

    只对 AOI 缺陷率类问题生效；找不到该过滤条件时返回空串（调用方跳过对照）。
    去掉过滤后的 SQL 仍由调用方过安全闸再执行。
    """
    columns = {
        str(column).strip().casefold()
        for column in (inspection_columns or ())
        if str(column or "").strip()
    }
    if (not sql or not columns
            or not _AOI_QUESTION.search(str(question or ""))):
        return ""
    dialect = _DIALECTS.get(str(engine or "").casefold())
    try:
        tree = sqlglot.parse_one(str(sql), read=dialect)
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    changed = False
    for where in list(tree.find_all(exp.Where)):
        terms = _and_terms(where.this)
        keep = [term for term in terms
                if not _inspection_positive_filter(term, columns)]
        if len(keep) == len(terms):
            continue
        changed = True
        if not keep:
            where.pop()
        elif len(keep) == 1:
            where.set("this", keep[0])
        else:
            where.set("this", exp.and_(*keep))
    if not changed:
        return ""
    return tree.sql(dialect=dialect) if dialect else tree.sql()


def aoi_defect_rate_violation(
    sql: str,
    *,
    engine: str = "",
    question: str = "",
    inspection_columns: Iterable[str] = (),
) -> str:
    """AOI 缺陷率必须只统计 `inspection_qty > 0` 的行（题 6）。

    真机：`inspection_qty=0` 却记了 4,795 颗锡球缺陷的异常行会把缺陷率
    从 0.0124% 放大到 0.2327%（近 19 倍）。
    """
    text = str(question or "")
    columns = {
        str(column).strip().casefold()
        for column in (inspection_columns or ())
        if str(column or "").strip()
    }
    if not sql or not columns or not _AOI_DEFECT_QUESTION.search(text):
        return ""
    # “异常行本身有几条”要查未剔除的行，不能强制 inspection_qty>0。
    if (_ABNORMAL_ROWS_QUESTION.search(text)
            and "剔除" not in text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    uses_inspection = any(
        isinstance(node, exp.Column)
        and str(node.name or "").casefold() in columns
        for node in tree.walk())
    if not uses_inspection:
        physical = "、".join(sorted(columns))
        return (
            f"AOI 缺陷统计也要先剔除检验数为 0 的异常行：请在 WHERE 里对物理列 "
            f"`{physical}` 加 > 0 过滤（如“锡球/表面缺陷数”直接 SUM 缺陷列时），"
            "否则异常行会把缺陷数放大"
        )
    # 只认 WHERE/HAVING 里的**行过滤**；SELECT 里 `CASE WHEN SUM(c12)>0` 是
    # 分母保护，不是过滤，不能当成已清洗。
    scopes = [*tree.find_all(exp.Where), *tree.find_all(exp.Having)]
    for scope in scopes:
        for node in scope.walk():
            if _inspection_positive_filter(node, columns):
                return ""
    physical = "、".join(sorted(columns))
    return (
        f"AOI 缺陷率只在 inspection_qty>0 的行上有效：请在 WHERE 里对物理列 "
        f"`{physical}`（即 inspection_qty）加 > 0 过滤（剔除检验数为 0 却记了"
        "缺陷的异常行），否则缺陷率会被放大近 19 倍"
    )


_YIELD_QUESTION = re.compile(r"良率")
#: 问题自己指定了首测/正常测试/重测口径时，才允许 test_type 过滤。
_YIELD_SCOPE_WORDS = re.compile(r"首测|正常测试|重测|回收")


def yield_scope_violation(
    sql: str, *, engine: str = "", question: str = "",
    test_type_columns: Iterable[str] = (),
) -> str:
    """问题没指定首测时，良率统计全部测试行（含重测）。

    真机：“上机测试良率，按产品类型” 被模型加上 `test_type='正常测试'`，
    良率从 88.56/91.53 变成 91.73/91.54（题库口径是全部测试行）。
    """
    text = str(question or "")
    columns = {
        str(column).strip().casefold()
        for column in (test_type_columns or ())
        if str(column or "").strip()
    }
    if (not sql or not columns or not _YIELD_QUESTION.search(text)
            or _YIELD_SCOPE_WORDS.search(text)):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    scopes = [*tree.find_all(exp.Where), *tree.find_all(exp.Having)]
    for scope in scopes:
        for node in scope.walk():
            if not isinstance(node, (exp.EQ, exp.In)):
                continue
            if _column_name(node.this).casefold() not in columns:
                continue
            values = {str(node.expression)}
            values.update(str(item) for item in getattr(node, "expressions", ()))
            if any("正常测试" in value for value in values):
                return (
                    "问题没有指定首测：良率应统计全部测试行（含重测），"
                    "不要加 `test_type = '正常测试'` 过滤；只有问题明确说"
                    "“首测/正常测试”才加该过滤"
                )
    return ""


_MACHINE_RANK = re.compile(r"机台")
_MACHINE_METRIC = re.compile(r"良率|排名|对比")
_HAVING_100 = re.compile(r"HAVING\s+COUNT\s*\([^)]*\)\s*>=\s*(\d+)", re.IGNORECASE)


def machine_ranking_threshold_violation(
    sql: str, *, engine: str = "", question: str = "",
) -> str:
    """机台良率排名需过滤批次太少的机台（题 4：标准口径批次数≥100）。"""
    text = str(question or "")
    if (not sql or not _MACHINE_RANK.search(text)
            or not _MACHINE_METRIC.search(text)):
        return ""
    match = _HAVING_100.search(str(sql))
    if match and int(match.group(1)) >= 100:
        return ""
    return (
        "机台良率排名请过滤批次太少的机台：加 `HAVING COUNT(*) >= 100`；"
        "如需限定产品类型，用 `product_type = '颗粒'`（取值为 颗粒 / 内存条），"
        "不要写 '颗粒产品'；否则 1 批的小机台会排到前面"
    )


_RETEST_RECOVERY = re.compile(r"回收")
_RETEST_FILTER = re.compile(r"正常测试|test_type\s*<>|c2\s*<>", re.IGNORECASE)
_RETEST_BIN1 = re.compile(
    r"SUM\s*\(\s*c8\s*\)|SUM\s*\(\s*bin1\s*\)|\bbin1\s+AS\b|c8\s+AS\s+\w*bin1",
    re.IGNORECASE,
)


def retest_recovery_violation(
    sql: str, *, engine: str = "", question: str = "",
) -> str:
    """问题问“重测回收”时必须给出重测行的 BIN1/投入比例（题 5）。"""
    text = str(question or "")
    if not sql or not _RETEST_RECOVERY.search(text):
        return ""
    sql_text = str(sql)
    if _RETEST_FILTER.search(sql_text) and _RETEST_BIN1.search(sql_text):
        return ""
    return (
        "问题问的是重测回收：请分别统计重测行（test_type<>'正常测试'）的 "
        "SUM(bin1) 与 SUM(bin1+bin2+bin3+bin7+bin8+bin9)，"
        "并给出回收率 = SUM(bin1)/SUM(bins)，不要只给批次或总颗数"
    )


_DELETED_QUESTION = re.compile(r"删除|已删除")


def deleted_filter_violation(
    sql: str,
    *,
    engine: str = "",
    question: str = "",
    deleted_columns: Iterable[str] = (),
    default_columns: Iterable[str] = (),
) -> str:
    """有删除标记的表默认只取 `deleted = 0`（题 6：漏了 deleted 过滤导致总量偏差）。

    `default_columns` 是**列描述里声明了默认口径**的删除列（抽象 Schema 写的
    「默认只统计 deleted=0」）。这类表的所有统计题都强制过滤；没声明默认口径的
    库（如国投）仍只在 AOI/缺陷率问题上强制，避免影响存量问数。
    """
    text = str(question or "")
    columns = {
        str(column).strip().casefold()
        for column in (deleted_columns or ())
        if str(column or "").strip()
    }
    defaults = {
        str(column).strip().casefold()
        for column in (default_columns or ())
        if str(column or "").strip()
    }
    if _AOI_QUESTION.search(text):
        target = columns
    else:
        target = defaults
    if not sql or not target or _DELETED_QUESTION.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    scopes = [*tree.find_all(exp.Where), *tree.find_all(exp.Having)]
    for scope in scopes:
        for node in scope.walk():
            if not isinstance(node, (exp.EQ, exp.NEQ)):
                continue
            if _column_name(node.this).casefold() not in target:
                continue
            value = str(node.expression)
            if isinstance(node, exp.EQ) and value in {"0", "0.0", "'0'"}:
                return ""
            if isinstance(node, exp.NEQ) and value in {"1", "1.0", "'1'"}:
                return ""
    physical = sorted(target)
    names = "、".join(f"`{column}`" for column in physical)
    return (
        f"该表有删除标记列（deleted，物理列名：{names}）：除非问题明确要查已删除"
        f"数据，请默认加 `{physical[0]} = 0`（或 `{physical[0]} <> 1`）过滤，"
        "避免已删除行计入统计"
    )


_GROUP_QUESTION = re.compile(r"重点组|一般组|组别|各组|分组")


def _column_name(node) -> str:
    if isinstance(node, exp.Column):
        return str(node.name or "")
    if isinstance(node, exp.Paren):
        return _column_name(node.this)
    if isinstance(node, exp.Cast):
        return _column_name(node.this)
    # `COALESCE(c20, 0) = 0` 也是有效的删除过滤（模型对已删除列做空值兜底）。
    if isinstance(node, exp.Coalesce):
        return _column_name(node.this)
    return ""


def group_marker_filter_violation(
    sql: str,
    *,
    engine: str = "",
    question: str = "",
    marker_columns: Iterable[str] = (),
    group_columns: Iterable[str] = (),
) -> str:
    """组别问题不能用“重点标识/标志”列做过滤（题 66）。

    真机：问题“各重点组的平均收入”，模型写成 `WHERE c1 = '重点'`——
    c1 是重点等级标记（* / ** / ***），组别在另一列，过滤后 0 行。
    """
    text = str(question or "")
    markers = {
        str(column).strip().casefold()
        for column in (marker_columns or ())
        if str(column or "").strip()
    }
    groups = [
        str(column).strip()
        for column in (group_columns or ())
        if str(column or "").strip()
    ]
    if not sql or not markers or not _GROUP_QUESTION.search(text):
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败 fail-open
        return ""
    if tree is None:
        return ""
    for node in tree.walk():
        if not isinstance(node, (exp.EQ, exp.NEQ, exp.Like)):
            continue
        if _column_name(node.this).casefold() not in markers:
            continue
        value = node.expression
        if isinstance(value, exp.Literal) and value.is_string:
            target = "、".join(groups) if groups else "描述含“组别/分组”的列"
            return (
                "问题问的是组别（重点组/一般组）：组别过滤应作用在 "
                f"{target}；“重点标识/标志”列只表示等级（如 * / ** / ***），"
                "不能用它做过滤"
            )
    # 分组列同理：按“组别”统计时不能 GROUP BY 标识列（题 66：GROUP BY c1）。
    for node in tree.walk():
        if not isinstance(node, exp.Group):
            continue
        for sub in node.walk():
            if (isinstance(sub, exp.Column)
                    and _column_name(sub).casefold() in markers):
                target = "、".join(groups) if groups else "描述含“组别/分组”的列"
                return (
                    "问题按组别统计：请按 "
                    f"{target} 做 GROUP BY；“重点标识/标志”列只是等级标记"
                    "（如 * / ** / ***），不能作为分组列"
                )
    return ""


def patch_extremes_pair(sql: str, *, engine: str = "") -> str:
    """把“最高/最低”单行 SQL 补成两行 UNION（确定性兜底，题 17/35）。

    只认最安全的形状：顶层单 SELECT、无 GROUP BY、有 ORDER BY 与 LIMIT。
    补丁 = 原 SQL + 反转第一个排序方向（DESC↔ASC）的同构 SQL，两行都只取
    1 条（原 LIMIT 10 这类“只列最高 Top10”会漏掉最低端，统一收紧成端点）。
    其他形状一律返回空串（交给校验与重试）。
    """
    if not sql:
        return ""
    try:
        tree = sqlglot.parse_one(
            str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    except Exception:  # noqa: BLE001 —— 解析失败退空
        return ""
    if not isinstance(tree, exp.Select):
        return ""
    if tree.args.get("group") is not None:
        return ""
    order = tree.args.get("order")
    limit = tree.args.get("limit")
    if not order or limit is None:
        return ""
    try:
        if int(str(limit.expression)) < 1:
            return ""
    except (TypeError, ValueError):
        return ""
    expressions = list(order.expressions or [])
    if not expressions:
        return ""
    first = expressions[0]
    if not isinstance(first, exp.Ordered):
        return ""
    flipped = sqlglot.parse_one(
        str(sql), read=_DIALECTS.get(str(engine or "").casefold()))
    flipped_order = flipped.args.get("order")
    flipped_first = flipped_order.expressions[0]
    flipped_first.set("desc", not bool(first.args.get("desc")))
    # 反转方向时保持原 NULL 排序语义：原 SQL 没写 NULLS 声明时不要凭空生成
    # （sqlglot 解析会给 DESC 填 nulls_first=True，生成的 `ASC NULLS FIRST` 会
    # 改变 PostgreSQL 默认语义）；显式声明则原样保留。
    has_explicit_nulls = re.search(
        r"\bnulls\s+(?:first|last)\b", str(sql), re.IGNORECASE) is not None
    if has_explicit_nulls:
        flipped_first.set("nulls_first", first.args.get("nulls_first"))
    else:
        flipped_first.set("nulls_first", None)
    dialect = _DIALECTS.get(str(engine or "").casefold())
    one = exp.Limit(expression=exp.Literal(this="1", is_string=False))
    tree.set("limit", one)
    flipped.set("limit", exp.Limit(
        expression=exp.Literal(this="1", is_string=False)))
    return (f"({tree.sql(dialect=dialect)}) UNION ALL "
            f"({flipped.sql(dialect=dialect)})")


__all__ = ["metric_semantics_violation", "file_token_literal_violation",
           "group_count_violation", "rank_filter_violation",
           "top_n_limit_violation", "extremes_pair_violation",
           "difference_violation", "group_marker_filter_violation",
           "aoi_defect_rate_violation", "deleted_filter_violation",
           "machine_ranking_threshold_violation",
           "retest_recovery_violation", "patch_extremes_pair"]
