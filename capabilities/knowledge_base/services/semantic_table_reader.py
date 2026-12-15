#!/usr/bin/python3
# -*- coding:utf-8 -*-
"""语义发布专用表格读取：补齐缺失表头 + 展平日期/星期分组。

只在「文件表格 → semantic 发布」链路使用；RAG 解析与可信度判定仍走
`jonex_core.capability.atomic.rag.table_reader` 的既有逻辑，避免改变检索侧
对表头层级的判定。

处理三类常见问题：

1. 首行 A/B 表头为空但处在合并表头区（A1:A2 / B1:B2）→ 把左侧列纳入区域，
   并用下方取值推断候选表头（餐次/品类/…），人工可在转换预览里改。
2. 数据区纵向合并（A3:A15 的 早/午/晚）→ 向下填充，否则按餐次过滤时只有
   首行有值。
3. 星期/日期分组宽表（星期一/总数量/剩余数量 × N）→ 展平为
   `星期一_菜品` / `星期一_总数量` / `星期一_剩余数量`，并丢弃夹在表头下的
   日期序号行。
"""
from __future__ import annotations

import io
import re
from datetime import date, timedelta
from typing import Any

try:  # pragma: no cover - openpyxl 在测试环境可用；缺库时回退旧读取
    import openpyxl
except Exception:  # noqa: BLE001
    openpyxl = None  # type: ignore[assignment]

try:  # pragma: no cover - xlrd 只用于旧版 .xls；缺库时 .xls 回退旧读取
    import xlrd
except Exception:  # noqa: BLE001
    xlrd = None  # type: ignore[assignment]

from jonex_core.capability.atomic.rag.table_reader import (
    TableDocument,
    _header_levels,
    _merged_cells_in_region,
    _sheet_regions,
    _trim_row,
    classify_table,
    extract_units,
    render_cell,
)

_DAY_RE = re.compile(r"^(星期|周)[一二三四五六日天]$")
_DATE_RE = re.compile(
    r"^\d{4}[-/.]\d{1,2}([-/.]\d{1,2})?$"
    r"|^\d{1,2}[-/.]\d{1,2}$"
    r"|^\d{1,2}月\d{1,2}日?$"
)
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")
_MEAL_WORDS = {
    "早", "午", "晚", "早餐", "午餐", "晚餐", "早点", "午饭", "晚饭",
}


_WEEKDAY_SUFFIX_RE = re.compile(
    r"^(\d{4}[-/.]\d{1,2}[-/.]\d{1,2})\s*[（(]\s*(?:周|星期)[一二三四五六日天]\s*[）)]$"
)


def _normalize_date_text(value: str) -> str:
    """`2026-11-19（周四）` / `2026/11/18(周三)` → 纯日期文本。

    报表常把星期写进日期单元格；发布后日期列是文本，保留后缀会让
    `WHERE 日期 = '2026-11-19'` 这类等值过滤匹配 0 行。
    """
    text = str(value or "").strip()
    match = _WEEKDAY_SUFFIX_RE.match(text)
    if not match:
        return value
    return match.group(1).replace("/", "-").replace(".", "-")


def _is_day_header(value: str) -> bool:
    text = str(value or "").strip()
    return bool(_DAY_RE.match(text) or _DATE_RE.match(text))


def _is_number(value: str) -> bool:
    return bool(_NUMBER_RE.match(str(value or "").strip()))


def _is_date_serial(value: str) -> bool:
    text = str(value or "").strip()
    if not _NUMBER_RE.match(text):
        return False
    try:
        number = float(text)
    except ValueError:
        return False
    # Excel 日期序号（1900 系统）：2000-01-01 ≈ 36526，2100 ≈ 73415。
    return 20000 <= number <= 80000


def _excel_serial_to_date(value: str) -> str:
    """Excel 日期序号 → `YYYY-MM-DD`；非序号原样返回。"""
    text = str(value or "").strip()
    if not _is_date_serial(text):
        return text
    try:
        # Excel 1900 日期系统（含历史闰年 bug）的常用基准。
        return (date(1899, 12, 30) + timedelta(days=int(float(text)))).isoformat()
    except (TypeError, ValueError, OverflowError):
        return text


def _column_values(rows: list[list[str]], index: int, limit: int = 200) -> list[str]:
    values: list[str] = []
    for row in rows[:limit]:
        if index < len(row):
            text = str(row[index] or "").strip()
            if text:
                values.append(text)
    return values


def infer_header_from_values(
    values: list[str], *, fallback: str = "内容",
) -> str:
    """从列下方取值推断一个候选表头（人工可在预览里改）。"""
    cleaned = [str(value or "").strip() for value in values if str(value or "").strip()]
    unique = list(dict.fromkeys(cleaned))
    if not unique:
        return fallback
    if all(value in _MEAL_WORDS for value in unique):
        return "餐次"
    if all(_is_day_header(value) for value in unique):
        return "日期"
    if all(_is_number(value) for value in unique):
        return "数值"
    # 短标签枚举（中式/粉面/粥品…）→ 品类；允许少量长尾（签名行）。
    short = [
        value for value in unique
        if len(value) <= 6 and not re.search(r"[，。；;：:,]", value)
    ]
    if len(unique) >= 4 and len(short) >= max(4, int(len(unique) * 0.8)):
        return "品类"
    return fallback


def _fill_merged_values(
    ws: Any, rows: list[list[str]], *, start_row: int, end_row: int,
    origin_col: int,
) -> None:
    """把**数据区**纵向/横向合并单元格的值向下/向右填充。

    表头行（start_row）上的合并（D1:D2 这类二级表头）不填：那一行可能
    同时是日期序号行，填了会被当成数据；表头展开由 `_flatten_grouped_headers`
    负责。
    """
    for merged in ws.merged_cells.ranges:
        if merged.min_row <= start_row:
            continue
        if merged.max_row < start_row or merged.min_row > end_row:
            continue
        if merged.max_col < origin_col:
            continue
        value = render_cell(ws.cell(row=merged.min_row, column=merged.min_col))
        if not str(value or "").strip():
            continue
        for row in range(merged.min_row, min(merged.max_row, end_row) + 1):
            rel_row = row - start_row
            if rel_row < 0 or rel_row >= len(rows):
                continue
            for col in range(merged.min_col, merged.max_col + 1):
                rel_col = col - origin_col
                if 0 <= rel_col < len(rows[rel_row]):
                    rows[rel_row][rel_col] = value


def _drop_header_metadata_row(
    headers: list[str], rows: list[list[str]],
) -> bool:
    """丢弃表头下的日期序号行（全为日期序号且落在日期/星期列）。

    这类行是宽表表头的第二行（2025-03-31 的 Excel 序号），不是数据。
    """
    if not rows:
        return False
    group_positions = {
        index for index, header in enumerate(headers)
        if _is_day_header(header)
    }
    if not group_positions:
        return False
    first = rows[0]
    non_empty = [
        (index, str(value or "").strip())
        for index, value in enumerate(first)
        if str(value or "").strip()
    ]
    if not non_empty:
        return False
    if not all(index in group_positions for index, _ in non_empty):
        return False
    return all(_is_date_serial(value) for _, value in non_empty)


_MEASURE_HINTS = (
    "数量", "金额", "余额", "收入", "成本", "利润", "占比", "同比", "环比",
    "库存", "人数", "单价", "总价", "剩余", "总数", "值", "率",
)


def detect_pivot_plan(
    headers: list[str], rows: list[list[str]],
    date_by_group: dict[int, str] | None = None,
) -> dict | None:
    """识别「可明确逆透视」的日期/星期分组宽表。

    只有同时满足下面全部条件才返回计划（自动转换）；任何一条不满足都返回
    None，由人处理：

    - ≥2 个日期/星期类分组表头，且分组覆盖到最后一列；
    - 每组宽度一致，组内子列（含推断出的首列）完全一致且不重复；
    - 至少一个子列是度量（数量/金额/余额/…）或数值列；
    - 第一组之前至少有一个行维度列；
    - 逆透视后行数不超过 `MAX_UNPIVOT_ROWS`。
    """
    positions = [
        index for index, header in enumerate(headers)
        if _is_day_header(header)
    ]
    if len(positions) < 2 or positions[0] == 0:
        return None
    if len(set(str(headers[index]).strip() for index in positions)) != len(positions):
        return None

    groups: list[dict] = []
    for order, start in enumerate(positions):
        end = positions[order + 1] if order + 1 < len(positions) else len(headers)
        if end - start < 2:
            return None
        first_values = _column_values(rows, start)
        if first_values and all(_is_number(value) for value in first_values):
            first_sub = "数值"
        else:
            first_sub = "菜品"
        sub_headers = [first_sub, *[
            str(headers[index] or "").strip() for index in range(start + 1, end)
        ]]
        if any(not name for name in sub_headers) or len(set(sub_headers)) != len(sub_headers):
            return None
        groups.append({
            "label": str(headers[start]).strip(),
            "start": start,
            "end": end,
            "sub_headers": sub_headers,
        })

    first_subs = groups[0]["sub_headers"]
    if any(group["sub_headers"] != first_subs for group in groups[1:]):
        return None
    if not any(any(hint in name for hint in _MEASURE_HINTS) for name in first_subs):
        return None
    if len(rows) * len(groups) > 10000:
        return None

    labels = [group["label"] for group in groups]
    if all(_DAY_RE.match(label) for label in labels):
        group_key = "星期"
    elif all(_DATE_RE.match(label) for label in labels):
        group_key = "日期"
    else:
        group_key = "分组"
    dates = {
        group["start"]: str((date_by_group or {}).get(group["start"]) or "")
        for group in groups
    }
    return {
        "row_dimensions": list(headers[:positions[0]]),
        "group_key": group_key,
        "sub_headers": first_subs,
        "groups": groups,
        "dates": dates,
        "has_dates": any(dates.values()),
        "auto": True,
    }


def apply_pivot_plan(
    headers: list[str], rows: list[list[str]], plan: dict,
) -> tuple[list[str], list[list[str]], set[int]]:
    """按计划把宽表转成长表，返回 (新表头, 新行, 被推断列下标)。"""
    base_count = len(plan["row_dimensions"])
    has_dates = bool(plan.get("has_dates"))
    out_headers = [
        *plan["row_dimensions"], plan["group_key"],
        *(["日期"] if has_dates else []),
        *plan["sub_headers"],
    ]
    out_rows: list[list[str]] = []
    for row in rows:
        dims = [
            str(row[index] or "") if index < len(row) else ""
            for index in range(base_count)
        ]
        for group in plan["groups"]:
            values = [
                str(row[index] or "") if index < len(row) else ""
                for index in range(group["start"], group["end"])
            ]
            if not any(value.strip() for value in values):
                continue
            date_value = (
                [str(plan.get("dates", {}).get(group["start"]) or "")]
                if has_dates else []
            )
            out_rows.append([*dims, group["label"], *date_value, *values])
    return out_headers, out_rows, set(range(len(out_headers)))


def _flatten_grouped_headers(
    headers: list[str], rows: list[list[str]],
) -> tuple[list[str], set[int]]:
    """星期/日期分组宽表展平，返回 (新表头, 被推断列下标)。"""
    positions = [
        index for index, header in enumerate(headers)
        if _is_day_header(header)
    ]
    if len(positions) < 2:
        return headers, set()
    inferred: set[int] = set()
    out = list(headers)
    for order, start in enumerate(positions):
        end = positions[order + 1] if order + 1 < len(positions) else len(headers)
        label = str(headers[start] or "").strip()
        if not label:
            continue
        for index in range(start, end):
            if index == start:
                values = _column_values(rows, index)
                sub = "数值" if values and all(_is_number(v) for v in values) else "菜品"
                inferred.add(index)
            else:
                sub = str(headers[index] or "").strip()
                if not sub:
                    values = _column_values(rows, index)
                    sub = infer_header_from_values(values, fallback="数值")
                    inferred.add(index)
            out[index] = f"{label}_{sub}"
    return out, inferred


def read_semantic_xlsx_documents(data: bytes, label: str) -> list[TableDocument]:
    """语义发布专用 xlsx 读取（失败回退旧读取）。"""
    if openpyxl is None:
        from jonex_core.capability.atomic.rag.table_reader import (
            read_table_documents_from_bytes,
        )

        return read_table_documents_from_bytes(data, label)
    try:
        workbook = openpyxl.load_workbook(
            io.BytesIO(data), data_only=True, read_only=False,
        )
    except Exception:  # noqa: BLE001
        from jonex_core.capability.atomic.rag.table_reader import (
            read_table_documents_from_bytes,
        )

        return read_table_documents_from_bytes(data, label)
    return _read_semantic_workbook(workbook, label)


def read_semantic_xls_documents(data: bytes, label: str) -> list[TableDocument]:
    """语义发布专用旧版 .xls 读取（xlrd → openpyxl 工作簿，复用 xlsx 逻辑）。"""
    if openpyxl is None or xlrd is None:
        from jonex_core.capability.atomic.rag.table_reader import (
            read_table_documents_from_bytes,
        )

        return read_table_documents_from_bytes(data, label)
    try:
        workbook = _xls_to_workbook(data)
    except Exception:  # noqa: BLE001
        from jonex_core.capability.atomic.rag.table_reader import (
            read_table_documents_from_bytes,
        )

        return read_table_documents_from_bytes(data, label)
    return _read_semantic_workbook(workbook, label)


def _xls_cell_value(book: Any, cell: Any) -> Any:
    """xlrd 单元格 → openpyxl 可写的值（日期/数字/文本）。"""
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            value = xlrd.xldate_as_datetime(cell.value, book.datemode)
        except Exception:  # noqa: BLE001 —— 坏日期值原样回退
            return cell.value
        if value.hour or value.minute or value.second:
            return value
        return value.date()
    if cell.ctype == xlrd.XL_CELL_NUMBER:
        number = cell.value
        return int(number) if float(number).is_integer() else number
    if cell.ctype == xlrd.XL_CELL_BOOLEAN:
        return "TRUE" if cell.value else "FALSE"
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return ""
    if cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
        return None
    return str(cell.value)


def _xls_to_workbook(data: bytes):
    """.xls → openpyxl 工作簿（保留合并单元格，供语义读取复用）。"""
    book = xlrd.open_workbook(file_contents=data, formatting_info=True)
    workbook = openpyxl.Workbook()
    workbook.remove(workbook.active)
    for sheet in book.sheets():
        ws = workbook.create_sheet(title=str(sheet.name or "Sheet")[:31])
        for row_index in range(sheet.nrows):
            for col_index in range(sheet.ncols):
                cell = sheet.cell(row_index, col_index)
                value = _xls_cell_value(book, cell)
                if value is None or value == "":
                    continue
                ws.cell(row=row_index + 1, column=col_index + 1, value=value)
        for merged in getattr(sheet, "merged_cells", []) or []:
            rlo, rhi, clo, chi = merged
            if rhi > rlo or chi > clo:
                ws.merge_cells(
                    start_row=rlo + 1, start_column=clo + 1,
                    end_row=rhi, end_column=chi,
                )
    return workbook


def _read_semantic_workbook(workbook: Any, label: str) -> list[TableDocument]:
    """xlsx/.xls 共用：openpyxl 工作簿 → TableDocument 列表。"""
    documents: list[TableDocument] = []
    try:
        for sheet_index, ws in enumerate(workbook.worksheets):
            table_index = 0
            for region in _sheet_regions(ws):
                start_row = int(region["start_row"])
                end_row = int(region["end_row"])
                origin_col = int(region["origin_col"])

                # 首行空、但处在纵向合并表头区的左侧列（A1:A2 / B1:B2）
                # 也要纳入区域；否则餐次/品类这类列整段丢失。
                for merged in ws.merged_cells.ranges:
                    if (
                        merged.min_row == start_row
                        and merged.max_row > start_row
                        and merged.min_col < origin_col
                    ):
                        origin_col = int(merged.min_col)

                max_col = int(ws.max_column or origin_col)
                rows: list[list[str]] = []
                for row_index in range(start_row, end_row + 1):
                    values = _trim_row([
                        render_cell(ws.cell(row=row_index, column=column))
                        for column in range(origin_col, max_col + 1)
                    ])
                    if values:
                        rows.append([_normalize_date_text(value) for value in values])
                if not rows:
                    continue
                width = max(len(row) for row in rows)
                rows = [row + [""] * (width - len(row)) for row in rows]
                _fill_merged_values(
                    ws, rows, start_row=start_row, end_row=end_row,
                    origin_col=origin_col,
                )

                headers = list(rows[0])
                data_rows = [list(row) for row in rows[1:]]
                date_by_group: dict[int, str] = {}
                if _drop_header_metadata_row(headers, data_rows):
                    metadata_row = data_rows[0]
                    for index, value in enumerate(metadata_row):
                        text = str(value or "").strip()
                        if not text:
                            continue
                        if _is_date_serial(text):
                            date_by_group[index] = _excel_serial_to_date(text)
                        elif _DATE_RE.match(text):
                            date_by_group[index] = text.replace("/", "-").replace(".", "-")
                    data_rows = data_rows[1:]

                inferred: set[int] = set()
                for index, header in enumerate(headers):
                    if str(header or "").strip():
                        continue
                    values = _column_values(data_rows, index)
                    headers[index] = infer_header_from_values(
                        values, fallback=f"列{index + 1}",
                    )
                    inferred.add(index)

                pivot_plan = detect_pivot_plan(
                    headers, data_rows, date_by_group,
                )
                pivot_stats: dict | None = None
                if pivot_plan is not None:
                    # 可明确逆透视 → 直接转长表，不再走扁平表头。
                    headers, data_rows, pivot_inferred = apply_pivot_plan(
                        headers, data_rows, pivot_plan,
                    )
                    inferred = pivot_inferred
                    pivot_stats = {
                        "auto": True,
                        "row_dimensions": pivot_plan["row_dimensions"],
                        "group_key": pivot_plan["group_key"],
                        "sub_headers": pivot_plan["sub_headers"],
                        "groups": len(pivot_plan["groups"]),
                        "with_dates": bool(pivot_plan.get("has_dates")),
                        "rows_after": len(data_rows),
                    }
                    merged = []
                    levels = 1
                else:
                    # 不确定 → 保持方案二的扁平表头，由人在转换预览里处理。
                    day_header_count = sum(
                        1 for header in headers if _is_day_header(header)
                    )
                    headers, grouped_inferred = _flatten_grouped_headers(
                        headers, data_rows,
                    )
                    inferred |= grouped_inferred
                    if day_header_count >= 2:
                        pivot_stats = {
                            "auto": False,
                            "reason": "uncertain",
                            "groups": day_header_count,
                        }
                    merged = _merged_cells_in_region(
                        ws, start_row=start_row, end_row=end_row,
                        origin_col=origin_col,
                    )
                    levels = max(
                        1, _header_levels(
                            {"rows": [(start_row, headers)]}, merged,
                        ),
                    )
                units = extract_units(headers)
                fidelity, reasons = classify_table(
                    source="xlsx",
                    headers=headers,
                    rows=data_rows,
                    header_levels=levels,
                    merged_cells=merged,
                    units=units,
                )
                stats = {
                    "row_count": len(data_rows),
                    "column_count": len(headers),
                    "cell_count": len(data_rows) * len(headers),
                    "inferred_headers": sorted(inferred),
                }
                if pivot_stats is not None:
                    stats["pivot"] = pivot_stats
                documents.append(TableDocument(
                    source="xlsx",
                    sheet_name=str(ws.title or ""),
                    table_index=table_index,
                    headers=headers,
                    rows=data_rows,
                    header_levels=levels,
                    merged_cells=merged,
                    origin={
                        "sheet_index": sheet_index,
                        "row": start_row,
                        "column": origin_col,
                    },
                    units=units,
                    fidelity=fidelity,
                    reasons=reasons,
                    stats=stats,
                ))
                table_index += 1
    finally:
        try:
            workbook.close()
        except Exception:  # noqa: BLE001
            pass
    return documents


__all__ = [
    "infer_header_from_values",
    "read_semantic_xls_documents",
    "read_semantic_xlsx_documents",
]
