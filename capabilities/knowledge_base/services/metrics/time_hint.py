#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""问句里的中文时间范围 → `(time_from, time_to)`。

为什么需要：`ask_metric` 的时间窗是**显式参数**，问句里的「7月份」不会自动生效。
真机（2026-11-15）用户问「7月份的AOI良率」拿到的是全期值，数字与问题对不上。

解析范围刻意保守 —— 只认**写法明确、含义唯一**的几种：

- `2026年10月12日至10月18日` / `2026-10-12 至 2026-10-18`（日区间；终点可省略年份/月份）
- `2026年10月18日` / `2026-11-19`（单日）
- `2026年7月` / `2026年7月份` / `7月份` / `7月`（无年份时按当前年；若该月在未来则取去年）
- `2026年`
- `本月` / `这个月` / `上个月` / `上月`
- `近N天` / `最近N天` / `过去N天`
- `今天` / `今日`

不认「最近一段时间」「上半年」这类需要业务口径的模糊说法 —— 猜错比不猜更糟
（会用一个看起来正确、实际口径不同的数字回答）。
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

_ISO_DATE = re.compile(r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)")
# 日区间必须比整月/单日先解析：`2026年10月12日至10月18日` 若先命中 `_YM`
# 会变成整月 10-01~10-31，覆盖校验会把合法问题误判成「起点早于数据覆盖」。
_ISO_RANGE = re.compile(
    r"(?<!\d)(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)"
    r"\s*(?:至|到|~|～|—|–)\s*"
    r"(?:(\d{4})[-/.])?(\d{1,2})[-/.](\d{1,2})(?!\d)"
)
_CN_RANGE = re.compile(
    r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]"
    r"\s*(?:至|到|~|～|—|–)\s*"
    r"(?:(\d{4})\s*年\s*)?(?:(\d{1,2})\s*月\s*)?(\d{1,2})\s*[日号]"
)
_CN_DATE = re.compile(r"(?:(\d{4})\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")
_YM = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月")
_YEAR = re.compile(r"(\d{4})\s*年(?!\s*\d)")
_MONTH = re.compile(r"(?<!\d)(\d{1,2})\s*月份?(?!\d)")
_RECENT_DAYS = re.compile(r"(?:近|最近|过去)\s*(\d{1,3})\s*天")
_THIS_MONTH = re.compile(r"(?:本月|这个月|当月)")
_LAST_MONTH = re.compile(r"(?:上个月|上月)")
_TODAY = re.compile(r"(?:今天|今日)")
_THIS_YEAR = re.compile(r"今年")


@dataclass(frozen=True)
class TimeHint:
    time_from: str
    time_to: str
    label: str


def _month_range(year: int, month: int) -> TimeHint:
    last = calendar.monthrange(year, month)[1]
    return TimeHint(f"{year:04d}-{month:02d}-01",
                    f"{year:04d}-{month:02d}-{last:02d}",
                    f"{year:04d}-{month:02d}")


def _day_range(start: date, end: date) -> TimeHint:
    return TimeHint(start.isoformat(), end.isoformat(),
                    f"{start.isoformat()} 至 {end.isoformat()}")


def _safe_date(year: int, month: int, day: int) -> Optional[date]:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _infer_year(month: int, today: date) -> int:
    """无年份时按「更可能是历史数据」取年：未来月份取去年（与 `_MONTH` 同口径）。"""
    return today.year if month <= today.month else today.year - 1


def parse_time_hint(question: str,
                    now: Optional[datetime] = None) -> Optional[TimeHint]:
    """从问句里解析时间范围；没有明确说法时返回 None（**不猜**）。"""
    text = str(question or "")
    if not text.strip():
        return None
    today = (now or datetime.now()).date()

    # 明确日区间（“2026年10月12日至10月18日”）：比整月/单日更具体，最先解析。
    # 区间写法一旦命中但日期非法，直接返回 None —— 不回退到整月/单日，避免
    # 把「查到一半的窗口」交给覆盖校验或 SQL 生成。
    match = _ISO_RANGE.search(text)
    if match:
        year_from, month_from, day_from = (
            int(match.group(1)), int(match.group(2)), int(match.group(3)))
        year_to = int(match.group(4)) if match.group(4) else year_from
        month_to, day_to = int(match.group(5)), int(match.group(6))
        if not match.group(4) and month_to < month_from:
            year_to += 1
        start = _safe_date(year_from, month_from, day_from)
        end = _safe_date(year_to, month_to, day_to)
        return _day_range(start, end) if (
            start is not None and end is not None and end >= start) else None

    match = _CN_RANGE.search(text)
    if match:
        month_from, day_from = int(match.group(2)), int(match.group(3))
        year_from = (int(match.group(1)) if match.group(1)
                     else _infer_year(month_from, today))
        month_to = int(match.group(5)) if match.group(5) else month_from
        day_to = int(match.group(6))
        year_to = int(match.group(4)) if match.group(4) else year_from
        if not match.group(4) and month_to < month_from:
            year_to += 1
        start = _safe_date(year_from, month_from, day_from)
        end = _safe_date(year_to, month_to, day_to)
        return _day_range(start, end) if (
            start is not None and end is not None and end >= start) else None

    # 明确日历日期（“截至 2026-11-19”）：单日窗口。放在年月之前（更具体）。
    match = _ISO_DATE.search(text)
    if match:
        try:
            single = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            single = None
        if single is not None:
            value = single.isoformat()
            return TimeHint(value, value, value)

    # 中文单日（“2026年10月18日的发电量”）：同样比整月更具体。
    match = _CN_DATE.search(text)
    if match:
        month, day = int(match.group(2)), int(match.group(3))
        year = (int(match.group(1)) if match.group(1)
                else _infer_year(month, today))
        single = _safe_date(year, month, day)
        if single is not None:
            value = single.isoformat()
            return TimeHint(value, value, value)

    match = _YM.search(text)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
        if 1 <= month <= 12:
            return _month_range(year, month)

    match = _RECENT_DAYS.search(text)
    if match:
        days = max(1, min(int(match.group(1)), 3660))
        start = today - timedelta(days=days - 1)
        return TimeHint(start.isoformat(), today.isoformat(), f"近{days}天")

    if _TODAY.search(text):
        return TimeHint(today.isoformat(), today.isoformat(), "今天")

    if _THIS_MONTH.search(text):
        return _month_range(today.year, today.month)

    if _LAST_MONTH.search(text):
        year, month = (today.year, today.month - 1) if today.month > 1 \
            else (today.year - 1, 12)
        return _month_range(year, month)

    match = _YEAR.search(text)
    if match:
        year = int(match.group(1))
        return TimeHint(f"{year:04d}-01-01", f"{year:04d}-12-31", f"{year:04d}")

    match = _MONTH.search(text)
    if match:
        month = int(match.group(1))
        if 1 <= month <= 12:
            # 无年份：取当前年；若该月还没到，按「去年同月」理解（问历史数据更常见）。
            year = today.year if month <= today.month else today.year - 1
            return _month_range(year, month)

    # 「今年」（含「今年以来」）：明确指当前自然年；放在 `_MONTH` 之后，让
    # 「今年 5 月」仍按月份（更具体）解析。此前不认「今年」→ 时间窗为 None，
    # 「今年以来的月度趋势」在覆盖校验里直接放行（真实口径问题由覆盖校验兜住）。
    if _THIS_YEAR.search(text):
        return TimeHint(f"{today.year:04d}-01-01",
                        f"{today.year:04d}-12-31", f"{today.year:04d}年")

    return None


_LATEST_WORDS = re.compile(r"最新日期|最新一天|最新日|最新数据|截至数据最新")


def resolve_question_time(
    question: str, coverage: Optional[dict] = None,
    now: Optional[datetime] = None,
) -> Optional[TimeHint]:
    """问题时间窗：先按问句解析；无明确时间时，「最新日期」类问题用表覆盖的 max。

    “截至数据最新日期”本身不含日历值，只有结合表覆盖（`coverage.to`）才能落成
    单日窗口——它是「截至某日必须等值过滤」校验的输入。
    """
    hint = parse_time_hint(question, now=now)
    if hint is not None:
        return hint
    if isinstance(coverage, dict) and coverage.get("to"):
        if _LATEST_WORDS.search(str(question or "")):
            latest = str(coverage["to"])
            return TimeHint(latest, latest, "最新日期")
    return None


_TEMPORAL_TYPE_PREFIXES = ("date", "time")  # date / datetime / timestamp / time
_TEMPORAL_NAME = re.compile(r"(?:^|_)(?:date|dt|day|month|time)(?:$|_)")
_TEMPORAL_DESC_WORDS = ("日期", "时间", "年月")


def _has_temporal_column(columns: list) -> bool:
    """表里是否有日期/时间列（类型、列名或中文描述任一即可）。

    无 `coverage` 不等于「表没有日期维度」：database 源由 catalog 生成，
    `coverage` 只在表格发布链路由发布 spec 写入。只靠「列名/描述里有没有
    ‘10月’」判 `_YM` 会把 `stat_date date` 这种标准日期列误判成无日期维度。
    """
    for column in columns or []:
        if not isinstance(column, dict):
            continue
        column_type = str(column.get("type") or "").strip().lower()
        if column_type.startswith(_TEMPORAL_TYPE_PREFIXES):
            return True
        name = str(
            column.get("name") or column.get("logical_name") or ""
        ).strip().lower()
        if _TEMPORAL_NAME.search(name):
            return True
        description = str(column.get("description") or "")
        if any(word in description for word in _TEMPORAL_DESC_WORDS):
            return True
    return False


def missing_time_dimension_violation(
    time_hint: Optional[TimeHint], question: str, columns: list,
) -> str:
    """表无任何日期维度（无 coverage 且列里没有日期列）、问题却要按某月统计 → 拒答原因。

    只对**明确月份**（`YYYY-MM`）生效；表里有日期/时间列，或列名/描述已经用
    期间承载（如 b8 的“2026年截止10月综合得分”），视为可回答，不拒答。
    """
    if time_hint is None:
        return ""
    if not re.match(r"^\d{4}-\d{2}$", str(time_hint.label or "")):
        return ""
    if _has_temporal_column(columns):
        return ""
    month = int(time_hint.time_from[5:7])
    needles = {
        f"{month}月", f"{month:02d}月",
        str(time_hint.label or ""), time_hint.time_from[:7],
    }
    haystack = " ".join(
        str((column or {}).get(key) or "")
        for column in (columns or []) if isinstance(column, dict)
        for key in ("name", "description")
    )
    if any(needle and needle in haystack for needle in needles):
        return ""
    return (
        f"该表没有日期维度，无法按 {time_hint.label}"
        f"（{time_hint.time_from} 至 {time_hint.time_to}）统计"
    )


def coverage_violation(time_hint: Optional[TimeHint], coverage) -> str:
    """问题时间窗 vs 表日期覆盖：起点不在覆盖内 → 返回拒答原因（空串=通过）。

    判据刻意只卡**起点**：报表数据通常截止到某个日期（问题窗尾部超出覆盖＝
    “截至 X 的最新数据”，是正常口径）；而问题窗起点早于数据覆盖起点时，
    问题要求的那段历史根本没有数据（如问“5 月”但表只有 11 月、问“今年以来”
    但表只有 16 天），必须拒答而不是拿部分数据充数。
    """
    if time_hint is None or not isinstance(coverage, dict):
        return ""
    cover_from = str(coverage.get("from") or "").strip()
    cover_to = str(coverage.get("to") or "").strip()
    question_from = str(time_hint.time_from or "").strip()
    question_to = str(time_hint.time_to or "").strip()
    if not (cover_from and cover_to and question_from and question_to):
        return ""
    if question_from < cover_from or question_from > cover_to:
        return (
            f"数据只覆盖 {cover_from} 至 {cover_to}，"
            f"无法回答 {time_hint.label}（{question_from} 至 {question_to}）期间的问题"
        )
    return ""


__all__ = ["TimeHint", "parse_time_hint", "resolve_question_time"]
